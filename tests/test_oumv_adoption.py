"""OUMV adoption: in-loop signal, callable pointers, branded impact, metrics."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.adapter_core import get_oumv_read_edit_advisory
from tokensafe.dashboard import Dashboard
from tokensafe.graph_engine import GraphEngine
from tokensafe.mcp_server import _note_oumv_used, handle_tool_call
from tokensafe.metrics import MetricsTracker
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe.retrofit import format_oumv_workspace_brief
from tokensafe.session_brief import build_workspace_brief


class OumvAdoptionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="oumv_adoption_")
        self.data = tempfile.mkdtemp(prefix="oumv_adoption_data_")
        self._env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.data,
            "TOKENSAFE_DB_PATH": os.path.join(self.data, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self._env.start()
        OUMVGateway._workspace_states.clear()
        OUMVGateway._port_liveness.clear()
        self.addCleanup(self._env.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(shutil.rmtree, self.data, True)
        self.addCleanup(OUMVGateway._workspace_states.clear)
        self.addCleanup(OUMVGateway._port_liveness.clear)

    def _write(self, rel, content):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def _react_repo(self):
        self._write("package.json", json.dumps({
            "name": "web",
            "dependencies": {"react": "^18.3.1"},
            "devDependencies": {"vite": "^5.4.0"},
        }))
        return self._write("src/App.tsx", "export function App() { return <div>ok</div>; }\n")

    def test_session_brief_status_does_not_silence_the_advisory(self):
        app = self._react_repo()
        OUMVGateway.status(workspace_dir=self.tmp, warm_graph=False, mark_used=False)
        self.assertFalse(OUMVGateway.was_recently_used(self.tmp))
        note = get_oumv_read_edit_advisory(self.tmp, app, "session-a")
        self.assertIsNotNone(note)
        self.assertIn("the oumv tool", note)
        self.assertNotIn("tokensafe:oumv", note)

        OUMVGateway.status(workspace_dir=self.tmp, warm_graph=False, mark_used=True)
        self.assertTrue(OUMVGateway.was_recently_used(self.tmp))
        self.assertIsNone(get_oumv_read_edit_advisory(self.tmp, app, "session-b"))

    def test_status_tool_call_does_not_silence_the_advisory(self):
        app = self._react_repo()
        handle_tool_call("oumv", {"action": "status", "workspace_dir": self.tmp})
        self.assertFalse(OUMVGateway.was_recently_used(self.tmp))
        note = get_oumv_read_edit_advisory(self.tmp, app, "session-status")
        self.assertIsNotNone(note)
        self.assertIn("brief", note)

    def test_status_only_does_not_mark_edits_oumv_informed(self):
        self._react_repo()
        self._write("src/a.ts", "export function foo() { return 1; }\n")
        handle_tool_call("oumv", {"action": "status", "workspace_dir": self.tmp})
        result = handle_tool_call("apply_edits", {
            "root": self.tmp,
            "verify": "off",
            "edits": [{
                "path": "src/a.ts",
                "hunks": [{
                    "target": "export function foo() { return 1; }",
                    "replacement": ["export function foo() { return 2; }"],
                }],
            }],
        })
        self.assertNotIn("isError", result, result)
        events = MetricsTracker().get_recent_events(limit=30)
        batch = next(ev for ev in events if ev["event_type"] == "BATCH_EDIT")
        self.assertIs(batch["details"].get("oumv_supported"), True)
        self.assertIsNot(batch["details"].get("oumv_informed"), True)

    def test_generated_texts_name_a_callable_free_tool(self):
        self._react_repo()
        brief = build_workspace_brief(self.tmp, include_live=False)
        self.assertIn("the oumv tool", brief)
        self.assertNotIn("tokensafe:oumv", brief)

        matrix = format_oumv_workspace_brief(self.tmp, include_live=False)
        self.assertIn("free of charge — use the oumv tool", matrix)
        self.assertIn("need Solo", matrix)
        self.assertNotIn("tokensafe:oumv", matrix)

    def test_apply_edits_impact_is_oumv_branded_and_flagged(self):
        self._write("package.json", json.dumps({
            "name": "app",
            "dependencies": {"react": "^18.3.1"},
            "devDependencies": {"vite": "^5.4.0"},
        }))
        self._write("src/a.ts", "export function foo() { return 1; }\n")
        self._write("src/b.ts", 'import { foo } from "./a";\nexport const bar = foo();\n')
        repo = os.path.realpath(self.tmp)
        GraphEngine.get_instance(repo)
        _note_oumv_used(repo)

        result = handle_tool_call("apply_edits", {
            "root": repo,
            "verify": "off",
            "edits": [{
                "path": "src/a.ts",
                "hunks": [{
                    "target": "export function foo() { return 1; }",
                    "replacement": ["export function foo() { return 2; }"],
                }],
            }],
        })
        text = result["content"][0]["text"]
        self.assertIn("oumv impact (static)", text)
        self.assertIn("oumv(action='understand'", text)
        self.assertIn("target='src/a.ts'", text)
        self.assertNotIn("repo_map(view='importers'", text)

        events = MetricsTracker().get_recent_events(limit=20)
        batch = next(ev for ev in events if ev["event_type"] == "BATCH_EDIT")
        self.assertIs(batch["details"].get("oumv_backed"), True)
        self.assertIs(batch["details"].get("oumv_informed"), True)
        self.assertIs(batch["details"].get("oumv_supported"), True)
        impact = next(ev for ev in events if ev["event_type"] == "IMPACT_HINT")
        self.assertIs(impact["details"].get("oumv_backed"), True)

    def test_adoption_math_from_event_details(self):
        tracker = MetricsTracker()
        sid = "session-adoption"
        for _ in range(8):
            tracker.record_event(sid, "TOOL_CALL", 0, 0, details={"tool": "smart_read_file", "oumv_stack": True})
        tracker.record_event(sid, "TOOL_CALL", 0, 0, details={"tool": "oumv", "action": "brief", "oumv_stack": True})
        tracker.record_event(sid, "TOOL_CALL", 0, 0, details={"tool": "oumv", "action": "status", "oumv_stack": True})
        for _ in range(5):
            tracker.record_event(sid, "TOOL_CALL", 0, 0, details={"tool": "smart_read_file", "oumv_stack": False})
        # A row written before the workspace verdict existed.
        tracker.record_event(sid, "TOOL_CALL", 0, 0, details={"tool": "smart_read_file"})
        for index in range(4):
            tracker.record_event(sid, "BATCH_EDIT", 0, 0, details={
                "oumv_supported": True,
                "oumv_informed": index < 2,
                "oumv_backed": index < 3,
            })
        tracker.record_event(sid, "BATCH_EDIT", 0, 0, details={"oumv_supported": False})

        adoption = tracker.get_oumv_adoption(days=30)
        self.assertEqual(adoption["tool_calls"], 16)
        self.assertEqual(adoption["oumv_calls"], 2)
        # The share divides by calls made where an adapter exists; no-adapter
        # calls and pre-5.15 rows are reported apart instead of counted as misses.
        self.assertEqual(adoption["tool_calls_in_oumv_scope"], 10)
        self.assertEqual(adoption["tool_calls_no_adapter"], 5)
        self.assertEqual(adoption["tool_calls_scope_unknown"], 1)
        self.assertEqual(adoption["oumv_calls_in_oumv_scope"], 2)
        self.assertEqual(adoption["oumv_call_share"], 0.2)
        self.assertEqual(adoption["oumv_call_share_all_calls"], 0.125)
        self.assertEqual(adoption["oumv_by_action"], {"brief": 1, "status": 1})
        self.assertEqual(adoption["supported_edits"], 4)
        self.assertEqual(adoption["oumv_informed_edits"], 2)
        self.assertEqual(adoption["oumv_backed_edits"], 3)
        self.assertEqual(adoption["oumv_backed_share"], 0.75)
        self.assertEqual(adoption["oumv_followthrough"], 1.0)
        self.assertEqual(adoption["oumv_informed_edit_sessions"], 1)
        self.assertEqual(adoption["supported_edit_sessions"], 1)

    def test_no_adapter_workspace_reports_no_share_instead_of_zero(self):
        """A Python-only repo is told not to call oumv; 0% there is not a miss."""
        tracker = MetricsTracker()
        for _ in range(6):
            tracker.record_event("s", "TOOL_CALL", 0, 0, details={"tool": "smart_read_file", "oumv_stack": False})
        adoption = tracker.get_oumv_adoption(days=30)
        self.assertEqual(adoption["tool_calls_in_oumv_scope"], 0)
        self.assertEqual(adoption["tool_calls_no_adapter"], 6)
        self.assertIsNone(adoption["oumv_call_share"])
        self.assertEqual(adoption["oumv_call_share_all_calls"], 0.0)

    def test_workspace_verdict_is_recorded_per_tool_call(self):
        """The denominator needs the target repo's answer, not the bound root's."""
        self._react_repo()
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain, exist_ok=True)

        handle_tool_call("repo_map", {"view": "tree", "project_path": self.tmp})
        handle_tool_call("repo_map", {"view": "tree", "project_path": plain})

        adoption = MetricsTracker().get_oumv_adoption(days=1)
        self.assertEqual(adoption["tool_calls"], 2)
        self.assertEqual(adoption["tool_calls_in_oumv_scope"], 1)
        self.assertEqual(adoption["tool_calls_no_adapter"], 1)

    def test_status_on_container_lists_repos(self):
        web = os.path.join(self.tmp, "web")
        api = os.path.join(self.tmp, "api")
        os.makedirs(os.path.join(web, "src"), exist_ok=True)
        os.makedirs(api, exist_ok=True)
        with open(os.path.join(web, "package.json"), "w", encoding="utf-8") as handle:
            json.dump({"dependencies": {"react": "^18.3.1"}, "devDependencies": {"vite": "^5.4.0"}}, handle)
        with open(os.path.join(web, "src", "App.tsx"), "w", encoding="utf-8") as handle:
            handle.write("export function App() { return null; }\n")
        with open(os.path.join(api, "go.mod"), "w", encoding="utf-8") as handle:
            handle.write("module example.com/api\n\ngo 1.21\n\nrequire github.com/gin-gonic/gin v1.9.0\n")
        with open(os.path.join(api, "main.go"), "w", encoding="utf-8") as handle:
            handle.write('package main\n\nimport "github.com/gin-gonic/gin"\n\nfunc main() { _ = gin.Default() }\n')

        status = OUMVGateway.status(workspace_dir=self.tmp, warm_graph=False, mark_used=False)
        self.assertTrue(status.get("container"))
        names = {row["name"] for row in status.get("repos") or []}
        self.assertIn("web", names)
        self.assertIn("api", names)
        self.assertTrue(any(row.get("oumvSupported") for row in status["repos"]))

    def test_dashboard_markdown_has_adoption_block(self):
        tracker = MetricsTracker()
        tracker.record_event("s1", "TOOL_CALL", 0, 0, details={"tool": "oumv", "action": "brief"})
        tracker.record_event("s1", "TOOL_CALL", 0, 0, details={"tool": "smart_read_file"})
        markdown = Dashboard(tracker).render_markdown()
        self.assertIn("OUMV Adoption (last 30 days)", markdown)

    def test_tool_call_records_the_oumv_action(self):
        self._react_repo()
        with patch.object(OUMVGateway, "_probe_candidates", return_value=None):
            result = handle_tool_call("oumv", {"action": "status", "workspace_dir": self.tmp})
        self.assertNotIn("isError", result)
        adoption = MetricsTracker().get_oumv_adoption(days=1)
        self.assertEqual(adoption["oumv_calls"], 1)
        self.assertEqual(adoption["oumv_by_action"].get("status"), 1)


if __name__ == "__main__":
    unittest.main()
