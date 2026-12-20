"""OUMV-first reads on supported stacks with a live bridge."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.adapter_core import build_directives
from tokensafe.mcp_server import handle_tool_call
from tokensafe.metrics import MetricsTracker
from tokensafe.workspace_facts import directive_facts

SOURCE = "export function demo() {\n  return 1;\n}\n"


class _TempRepo(unittest.TestCase):
    def setUp(self):
        self._orig = {k: os.environ.get(k) for k in
                      ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_HOME")}
        self.tmp = tempfile.mkdtemp(prefix="ts_oumv_first_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.data, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = self.data
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.data, "metrics.db")
        os.environ["TOKENSAFE_HOME"] = os.path.join(self.tmp, "home")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(self.root, exist_ok=True)
        self.file = os.path.join(self.root, "app.ts")
        with open(self.file, "w", encoding="utf-8") as handle:
            handle.write(SOURCE)

    def tearDown(self):
        for key, value in self._orig.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _call(self, **extra):
        args = {"path": "app.ts", "root": self.root}
        args.update(extra)
        return handle_tool_call("smart_read_file", args)


class DelegationTest(_TempRepo):
    def _live(self):
        return (
            patch("tokensafe.mcp_server._oumv_live", return_value=True),
            patch("tokensafe.mcp_server._oumv_supported_path", return_value=True),
            patch("tokensafe.mcp_server._oumv_graph_warm", return_value=True),
        )

    def test_live_supported_file_returns_a_compact_brief(self):
        p1, p2, p3 = self._live()
        with p1, p2, p3, \
             patch("tokensafe.mcp_server._oumv_brief_text",
                   return_value='{"target":"app.ts","targetResolved":true}') as brief, \
             patch("tokensafe.agent_firewall.AgentFirewall.record_cache") as record:
            res = self._call()
        self.assertTrue(res.get("_oumv_delegated"))
        text = res["content"][0]["text"]
        self.assertIn("// [OUMV live · brief app.ts]", text)
        self.assertIn('"targetResolved":true', text)
        brief.assert_called_once()
        record.assert_not_called()

    def test_no_live_bridge_falls_back_to_tokensafe(self):
        with patch("tokensafe.mcp_server._oumv_live", return_value=False), \
             patch("tokensafe.mcp_server._oumv_brief_text") as brief:
            res = self._call()
        self.assertFalse(res.get("_oumv_delegated"))
        self.assertEqual(brief.call_count, 0)
        self.assertIn("demo", res["content"][0]["text"])

    def test_static_graph_without_a_bridge_serves_the_brief(self):
        # The protocol promised OUMV-first reads; requiring a live dev server
        # made that promise dead (0 of 46 reads delegated on 2026-12-10).
        with patch("tokensafe.mcp_server._oumv_live", return_value=False), \
             patch("tokensafe.mcp_server._oumv_supported_path", return_value=True), \
             patch("tokensafe.mcp_server._oumv_graph_warm", return_value=True), \
             patch.dict(os.environ, {"TOKENSAFE_OUMV_READ": "static"}), \
             patch("tokensafe.mcp_server._oumv_brief_text",
                   return_value='{"target":"app.ts","targetResolved":true}'):
            res = self._call()
        self.assertTrue(res.get("_oumv_delegated"))
        self.assertIn("// [OUMV static · brief app.ts]", res["content"][0]["text"])

    def test_read_mode_live_keeps_the_bridge_gate(self):
        with patch("tokensafe.mcp_server._oumv_live", return_value=False), \
             patch("tokensafe.mcp_server._oumv_supported_path", return_value=True), \
             patch("tokensafe.mcp_server._oumv_graph_warm", return_value=True), \
             patch.dict(os.environ, {"TOKENSAFE_OUMV_READ": "live"}), \
             patch("tokensafe.mcp_server._oumv_brief_text") as brief:
            res = self._call()
        self.assertFalse(res.get("_oumv_delegated"))
        self.assertEqual(brief.call_count, 0)

    def test_read_mode_off_disables_delegation(self):
        p1, p2, p3 = self._live()
        with p1, p2, p3, patch.dict(os.environ, {"TOKENSAFE_OUMV_READ": "off"}), \
             patch("tokensafe.mcp_server._oumv_brief_text") as brief:
            res = self._call()
        self.assertFalse(res.get("_oumv_delegated"))
        self.assertEqual(brief.call_count, 0)

    def test_ranged_read_bypasses_delegation(self):
        p1, p2, p3 = self._live()
        with p1, p2, p3, patch("tokensafe.mcp_server._oumv_brief_text") as brief:
            self._call(start_line=1, end_line=2)
        self.assertEqual(brief.call_count, 0)

    def test_force_full_bypasses_delegation(self):
        p1, p2, p3 = self._live()
        with p1, p2, p3, patch("tokensafe.mcp_server._oumv_brief_text") as brief:
            self._call(force_full=True)
        self.assertEqual(brief.call_count, 0)

    def test_endpoint_read_uses_live_observe(self):
        endpoint = {"method": "POST", "path": "/api/x"}
        with patch("tokensafe.mcp_server._oumv_live", return_value=True), \
             patch("tokensafe.mcp_server.route_index.parse_endpoint", return_value=endpoint), \
             patch("tokensafe.mcp_server._oumv_observe_text",
                   return_value='{"evidence":{"provenance":"runtime"}}') as observe:
            res = handle_tool_call("smart_read_file", {"endpoint": "POST /api/x", "root": self.root})
        self.assertTrue(res.get("_oumv_delegated"))
        self.assertIn("// [TS: oumv observe L3 endpoint]", res["content"][0]["text"])
        observe.assert_called_once()

    def test_delegated_event_is_recorded_and_counted(self):
        p1, p2, p3 = self._live()
        with p1, p2, p3, patch("tokensafe.mcp_server._oumv_brief_text",
                               return_value='{"target":"app.ts","targetResolved":true}'):
            self._call()
        tracker = MetricsTracker()
        adoption = tracker.get_oumv_adoption()
        self.assertEqual(adoption["oumv_delegated"], 1)
        self.assertEqual(adoption["oumv_live_sessions"], 1)
        self.assertGreaterEqual(adoption["oumv_delegated_saved_tokens"], 0)


class LiveDirectiveTest(unittest.TestCase):
    def test_live_routing_adds_the_live_directive(self):
        facts = directive_facts("runtime: LIVE frontend=http://localhost:5173", ".")
        self.assertTrue(facts["live"])
        self.assertIn("• OUMV LIVE:", build_directives(**facts))

    def test_static_routing_omits_the_live_directive(self):
        facts = directive_facts("runtime: STATIC", ".")
        self.assertFalse(facts["live"])
        self.assertNotIn("• OUMV LIVE:", build_directives(**facts))


if __name__ == "__main__":
    unittest.main()
