"""Replay of the 5.10.10 tool + OUMV fixes over the MCP surface."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.adapter_core import get_oumv_read_edit_advisory
from tokensafe.graph_engine import GraphEngine
from tokensafe.mcp_server import handle_tool_call
from tokensafe.metrics import MetricsTracker
from tokensafe.oumv_gateway import OUMVGateway


class ToolsOumvReplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_tools_oumv_")
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.root, "src"), exist_ok=True)
        self.env = patch.dict(os.environ, {
            "HOME": self.tmp,
            "TOKENSAFE_DATA_DIR": os.path.join(self.tmp, "data"),
            "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(OUMVGateway._workspace_states.clear)
        self.addCleanup(OUMVGateway._port_liveness.clear)
        OUMVGateway._workspace_states.clear()
        OUMVGateway._port_liveness.clear()
        self._write("package.json", json.dumps({
            "dependencies": {"react": "^18.2.0"},
            "devDependencies": {"vite": "^5.0.0"},
        }))
        self._write("src/App.tsx", "export function App() { return <div>ok</div>; }\n")
        self._write("schema.prisma", "\n".join(f"model M{i} {{ id Int @id }}" for i in range(20)))
        self._write("dump.sql", "\n".join(f"INSERT INTO t VALUES ({i});" for i in range(40)))
        self._write("src/alpha.py", "def alpha_handler():\n    return 1\n")
        self._write("src/beta.py", "def beta_handler():\n    return 2\n")
        self._write("src/literal.py", "x = alpha_handler|beta_handler\n")
        self._write("data.py", "\n".join(f"x{i} = {i}" for i in range(10)) + "\n")

    def _write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_ranged_schema_read_is_a_read(self):
        for name, start, end, marker in (
            ("schema.prisma", 3, 6, "model M2"),
            ("dump.sql", 5, 8, "VALUES (4)"),
        ):
            res = handle_tool_call("smart_read_file", {
                "root": self.root, "path": name, "start_line": start, "end_line": end,
            })
            text = res["content"][0]["text"]
            self.assertIn("TOCP Raw Slice", text)
            self.assertNotIn("Schema Slice", text)
            self.assertIn(marker, text)

    def test_compute_input_contract_and_error_metering(self):
        ok = handle_tool_call("run_helper", {
            "action": "compute",
            "program": "RESULT = {'files': len(INPUT['files'])}",
            "paths": ["**/*.py"],
            "root": self.root,
        })
        self.assertIn('"files": 4', ok["content"][0]["text"])

        bad = handle_tool_call("run_helper", {
            "action": "compute",
            "program": "RESULT = FILES",
            "paths": ["**/*.py"],
            "root": self.root,
        })
        payload = json.loads(bad["content"][0]["text"])
        self.assertEqual(payload["error"], "program_error")
        self.assertIn("INPUT['files']", payload["hint"])
        tracked = MetricsTracker().get_recent_events(limit=30)
        compute = [e for e in tracked if e["event_type"] == "REPO_COMPUTE"]
        failed = [e for e in compute if not e["details"].get("ok")]
        self.assertTrue(failed)
        self.assertEqual(failed[0]["saved_tokens"], 0)
        self.assertIn("INPUT['files']", failed[0]["details"].get("hint") or "")

    def test_batch_regex_pre_detection_and_pattern_alias(self):
        res = handle_tool_call("scoped_search", {
            "pattern": "alpha_handler|beta_handler", "root": self.root,
        })
        text = res["content"][0]["text"]
        self.assertNotIn("isError", res)
        self.assertIn("alpha.py", text)
        self.assertIn("beta.py", text)

        batch = handle_tool_call("scoped_search", {
            "root": self.root,
            "queries": [{"pattern": "alpha_handler|beta_handler", "path": "src"}],
        })
        report = batch["content"][0]["text"]
        self.assertIn("literal.py", report)
        self.assertNotIn("auto-retried as regex", report)

    def test_status_brief_and_status_only_advisory(self):
        status = handle_tool_call("oumv", {"action": "status", "workspace_dir": self.root})
        payload = json.loads(status["content"][0]["text"])
        self.assertEqual(payload["status"], "STATIC_READY")
        self.assertEqual(payload["frontend"]["status"], "STATIC_SUPPORTED")
        self.assertEqual(payload["backend"]["status"], "NOT_DETECTED")
        self.assertEqual({a["profile"] for a in payload["adapters"]}, {"frontend"})
        self.assertNotIn("backend/unknown", [a["adapter"] for a in payload["adapters"]])
        self.assertIn("brief", payload["next"])

        self.assertFalse(OUMVGateway.was_recently_used(self.root))
        note = get_oumv_read_edit_advisory(
            self.root, os.path.join(self.root, "src", "App.tsx"), "replay-session"
        )
        self.assertIsNotNone(note)
        self.assertIn("brief", note)

        # brief answers {status: warming} on a cold graph (c4feccc).
        GraphEngine.get_instance(self.root)
        brief = handle_tool_call("oumv", {
            "action": "brief", "target": "src/App.tsx", "workspace_dir": self.root,
        })
        data = json.loads(brief["content"][0]["text"])
        self.assertIn("skeleton", data)
        self.assertIn("callSites", data)
        self.assertEqual(data["evidence"]["confidence"], "mixed")
        self.assertEqual(data["evidence"]["sections"]["callSites"], "probable")


if __name__ == "__main__":
    unittest.main()
