"""Proxy-stage OUMV read advisory: it appends to the tail, once, only where it applies."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import proxy_oumv_nudge
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe.proxy_oumv_nudge import ADVISORY_MARKER, append_read_advisory

BIG_READ = "export function App() {\n" + "\n".join(f"  const x{i} = {i};" for i in range(400)) + "\n}\n"


class ProxyOumvNudgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="proxy_nudge_")
        self.data = tempfile.mkdtemp(prefix="proxy_nudge_data_")
        self._env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.data,
            "TOKENSAFE_DB_PATH": os.path.join(self.data, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self._env.start()
        OUMVGateway._workspace_states.clear()
        OUMVGateway._port_liveness.clear()
        proxy_oumv_nudge.reset_seen()
        self.addCleanup(self._env.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(shutil.rmtree, self.data, True)
        self.addCleanup(OUMVGateway._workspace_states.clear)
        self.addCleanup(OUMVGateway._port_liveness.clear)
        self.addCleanup(proxy_oumv_nudge.reset_seen)

    def _react_repo(self):
        with open(os.path.join(self.tmp, "package.json"), "w", encoding="utf-8") as handle:
            json.dump({"name": "web", "dependencies": {"react": "^18.3.1"},
                       "devDependencies": {"vite": "^5.4.0"}}, handle)
        os.makedirs(os.path.join(self.tmp, "src"), exist_ok=True)
        with open(os.path.join(self.tmp, "src", "App.tsx"), "w", encoding="utf-8") as handle:
            handle.write(BIG_READ)
        return os.path.join(self.tmp, "src", "App.tsx")

    def _messages(self, path, tool="Read", content=BIG_READ, call_id="call_1"):
        return [
            {"role": "assistant", "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": tool, "arguments": json.dumps({"path": path})},
            }]},
            {"role": "tool", "tool_call_id": call_id, "content": content},
        ]

    def test_appends_one_advisory_to_a_supported_stack_read(self):
        app = self._react_repo()
        messages = self._messages(app)
        out, stats = append_read_advisory(messages, session_id="s1", workspace_dir=self.tmp)
        self.assertEqual(stats["nudged"], 1)
        self.assertEqual(stats["provider"], "react")
        self.assertIn(ADVISORY_MARKER, out[-1]["content"])
        self.assertIn("oumv(action='brief'", out[-1]["content"])
        # The original result is still there, byte for byte, before the note.
        self.assertTrue(out[-1]["content"].startswith(BIG_READ))

    def test_one_advisory_per_session_and_workspace(self):
        app = self._react_repo()
        first, _ = append_read_advisory(self._messages(app), session_id="s1", workspace_dir=self.tmp)
        self.assertIn(ADVISORY_MARKER, first[-1]["content"])
        second, stats = append_read_advisory(self._messages(app), session_id="s1", workspace_dir=self.tmp)
        self.assertEqual(stats["nudged"], 0)
        self.assertEqual(stats["skipped"], "already advised in this session")
        self.assertNotIn(ADVISORY_MARKER, second[-1]["content"])
        # A different session is told once as well.
        third, stats2 = append_read_advisory(self._messages(app), session_id="s2", workspace_dir=self.tmp)
        self.assertEqual(stats2["nudged"], 1)

    def test_only_the_trailing_result_is_touched(self):
        app = self._react_repo()
        messages = self._messages(app)
        messages.insert(0, {"role": "user", "content": "look at this"})
        out, stats = append_read_advisory(messages, session_id="s1", workspace_dir=self.tmp)
        self.assertEqual(stats["nudged"], 1)
        self.assertEqual(out[0], {"role": "user", "content": "look at this"})
        self.assertNotIn("content", out[1])  # the assistant turn is untouched
        self.assertIn(ADVISORY_MARKER, out[-1]["content"])

    def test_no_advisory_outside_a_supported_stack(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain, exist_ok=True)
        app = os.path.join(plain, "app.py")
        with open(app, "w", encoding="utf-8") as handle:
            handle.write(BIG_READ)
        out, stats = append_read_advisory(self._messages(app), session_id="s1", workspace_dir=plain)
        self.assertEqual(stats["nudged"], 0)
        self.assertEqual(stats["skipped"], "stack has no OUMV adapter")
        self.assertNotIn(ADVISORY_MARKER, out[-1]["content"])

    def test_small_results_and_oumv_aware_tools_are_left_alone(self):
        app = self._react_repo()
        _, small = append_read_advisory(
            self._messages(app, content="tiny"), session_id="s1", workspace_dir=self.tmp
        )
        self.assertEqual(small["skipped"], "result too small")
        _, aware = append_read_advisory(
            self._messages(app, tool="smart_read_file"), session_id="s1", workspace_dir=self.tmp
        )
        self.assertEqual(aware["skipped"], "tool is already OUMV-aware")

    def test_a_command_result_with_a_path_bearing_payload_is_not_a_read(self):
        app = self._react_repo()
        messages = self._messages(app, tool="Bash")
        _, stats = append_read_advisory(messages, session_id="s1", workspace_dir=self.tmp)
        self.assertEqual(stats["nudged"], 0)
        self.assertEqual(stats["skipped"], "not a read tool")

    def test_already_used_oumv_silences_the_advisory(self):
        app = self._react_repo()
        OUMVGateway.mark_oumv_used(self.tmp)
        _, stats = append_read_advisory(self._messages(app), session_id="s1", workspace_dir=self.tmp)
        self.assertEqual(stats["nudged"], 0)
        self.assertEqual(stats["skipped"], "OUMV already used in this workspace")

    def test_opt_out_env(self):
        app = self._react_repo()
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_OUMV_NUDGE": "0"}):
            _, stats = append_read_advisory(self._messages(app), session_id="s1", workspace_dir=self.tmp)
        self.assertEqual(stats["nudged"], 0)

    def test_a_live_runtime_points_at_observe(self):
        app = self._react_repo()
        with patch.object(OUMVGateway, "get_live_ports", return_value=[5173]):
            out, stats = append_read_advisory(
                self._messages(app), session_id="s1", workspace_dir=self.tmp
            )
        self.assertEqual(stats["nudged"], 1)
        self.assertIn("action='observe'", out[-1]["content"])

    def test_block_content_keeps_its_other_blocks(self):
        app = self._react_repo()
        messages = self._messages(app)
        messages[-1]["content"] = [{"type": "text", "text": BIG_READ}, {"type": "json", "id": "x"}]
        out, stats = append_read_advisory(messages, session_id="s1", workspace_dir=self.tmp)
        self.assertEqual(stats["nudged"], 1)
        self.assertEqual(len(out[-1]["content"]), 2)
        self.assertIn(ADVISORY_MARKER, out[-1]["content"][0]["text"])
        self.assertEqual(out[-1]["content"][1], {"type": "json", "id": "x"})


if __name__ == "__main__":
    unittest.main()
