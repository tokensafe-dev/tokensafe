"""Golden host-envelope contract tests across Antigravity, Claude Code, Cursor, ZCode, and Kimi."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import adapter_core, error_telemetry, host_session, protocol_enforcement

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE_DIR = os.path.join(PROJECT_ROOT, "tests", "fixtures", "host_envelopes")


def _load_fixture(name: str) -> dict:
    path = os.path.join(FIXTURE_DIR, name)
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


class HostEnvelopeFixturesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_env_fix_")
        self.data = os.path.join(self.tmp, "data")
        self.ws = os.path.join(self.tmp, "demo-repo")
        os.makedirs(self.data, exist_ok=True)
        os.makedirs(self.ws, exist_ok=True)
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.data,
                "TOKENSAFE_DB_PATH": os.path.join(self.data, "metrics.db"),
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
                "TOKENSAFE_TESTS": "1",
            },
        )
        self._env.start()
        error_telemetry.reset()
        self.addCleanup(self._env.stop)
        self.addCleanup(error_telemetry.reset)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_all_fixtures_parse_and_pretool_matcher_covers_bridge_and_direct_tools(self):
        names = sorted(n for n in os.listdir(FIXTURE_DIR) if n.endswith(".json"))
        self.assertGreaterEqual(len(names), 7)
        for name in names:
            data = _load_fixture(name)
            self.assertIn("tool_name", data, name)
            self.assertIn("host", data, name)
            self.assertIn("hook_event_name", data, name)

        with open(os.path.join(PROJECT_ROOT, "hooks.json"), "r", encoding="utf-8") as fh:
            hooks = json.load(fh)["token-optimizer"]
        matcher = hooks["PreToolUse"][0]["matcher"].split("|")
        for expected in ("call_mcp_tool", "smart_read_file", "scoped_search", "apply_edits"):
            self.assertIn(expected, matcher)

    def test_antigravity_call_mcp_tool_binds_tokensafe_and_ignores_third_party(self):
        ts_env = _load_fixture("antigravity_pre_tool_call_mcp.json")
        tp_env = _load_fixture("antigravity_pre_tool_third_party_mcp.json")
        post_env = _load_fixture("antigravity_post_tool_call_mcp.json")
        self.assertEqual(post_env["hook_event_name"], "PostToolUse")

        host_session.record_tool_call(
            ts_env["conversation_id"],
            self.ws,
            ts_env["host"],
            ts_env["tool_name"],
            ts_env["tool_input"],
        )
        conv, exact, _reason = host_session.resolve_conversation_details(
            "smart_read_file",
            ts_env["tool_input"]["Arguments"],
            workspace=self.ws,
            consume=True,
        )
        self.assertEqual(conv, ts_env["conversation_id"])
        self.assertTrue(exact)

        host_session.record_tool_call(
            tp_env["conversation_id"],
            self.ws,
            tp_env["host"],
            tp_env["tool_name"],
            tp_env["tool_input"],
        )
        conv_tp, exact_tp, _reason_tp = host_session.resolve_conversation_details(
            "execute_sql",
            tp_env["tool_input"]["Arguments"],
            workspace=self.ws,
            consume=True,
        )
        self.assertEqual(conv_tp, "")
        self.assertFalse(exact_tp)
        self.assertEqual(error_telemetry.get_summary(include_disk=False)["total"], 0)

    def test_claude_code_cursor_zcode_and_kimi_envelopes_handled_cleanly(self):
        cc = _load_fixture("claude_code_pre_tool_mcp.json")
        cur = _load_fixture("cursor_pre_tool_bash.json")
        zc = _load_fixture("zcode_pre_tool_mcp.json")
        km = _load_fixture("kimi_pre_tool_mcp.json")

        for env in (cc, zc, km):
            self.assertTrue(protocol_enforcement.is_tokensafe_mcp_tool(env["tool_name"]), env)

        verdict = adapter_core.screen_command(cur["tool_input"]["command"], cwd=self.ws)
        self.assertEqual(verdict["decision"], "allow")
        self.assertEqual(error_telemetry.get_summary(include_disk=False)["total"], 0)


if __name__ == "__main__":
    unittest.main()
