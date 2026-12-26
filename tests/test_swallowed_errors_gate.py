"""Regression gate: happy-path MCP, proxy, and audit flows must record zero swallowed exceptions."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import error_telemetry, host_session, session_audit
from tokensafe.metrics import MetricsTracker
from tokensafe.batch_editor import execute_batch_edits
from tokensafe.cache_normalizer import PromptCacheNormalizer
from tokensafe.mcp import read_tools
from tokensafe.mcp_gateway import MCPGateway
from tokensafe.proxy_pkg.ingress_compactor import compact_ingress_tool_results, reset_ingress_cache
from tokensafe.proxy_pkg.loop_breaker import detect_and_nudge_loop
from tokensafe.proxy_pkg.prompt_replay import (
    get_cached_prompt_replacement,
    put_cached_prompt_replacement,
    replay_historical_user_prompts,
    reset_prompt_replay_cache,
)
from tokensafe.proxy_pkg.tool_compressor import compress_wire_tools, reset_tool_compressor_cache
from tokensafe.scoped_search import ScopedSearch


class SwallowedErrorsGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_swallow_gate_")
        self.db = os.path.join(self.tmp, "metrics.db")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.tmp,
                "TOKENSAFE_DB_PATH": self.db,
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
                "TOKENSAFE_TESTS": "1",
            },
        )
        self._env.start()
        error_telemetry.reset()
        reset_ingress_cache()
        reset_prompt_replay_cache()
        reset_tool_compressor_cache()
        self.addCleanup(self._env.stop)
        self.addCleanup(error_telemetry.reset)
        self.addCleanup(shutil.rmtree, self.tmp, True)

        self.sample_py = os.path.join(self.tmp, "sample.py")
        with open(self.sample_py, "w", encoding="utf-8") as fh:
            fh.write(
                "def greet(name: str) -> str:\n"
                "    \"\"\"Return a greeting.\"\"\"\n"
                "    return f'hello {name}'\n\n"
                "def farewell(name: str) -> str:\n"
                "    return f'bye {name}'\n"
            )

    def _assert_zero_swallowed(self, stage: str):
        summary = error_telemetry.get_summary(include_disk=False, limit=20)
        self.assertEqual(
            summary.get("total", 0),
            0,
            f"Unexpected swallowed exception(s) during happy-path '{stage}': "
            f"{json.dumps(summary, ensure_ascii=False)}",
        )

    def test_mcp_and_edit_happy_paths_record_zero_swallowed_errors(self):
        tracker = MetricsTracker(db_path=self.db)
        read_res = read_tools.handle_smart_read_file(
            "smart_read_file",
            {"path": self.sample_py, "symbol": "greet"},
            tracker,
            {"tier": "solo"},
            False,
        )
        self.assertFalse(read_res.get("isError"), read_res)
        self._assert_zero_swallowed("smart_read_file")

        search_res = ScopedSearch.search("farewell", project_path=self.tmp, scope="all")
        self.assertIn("farewell", str(search_res))
        self._assert_zero_swallowed("scoped_search")

        edit_res = execute_batch_edits(
            edits=[{
                "path": "sample.py",
                "hunks": [{"target": "return f'bye {name}'", "replacement": "return f'goodbye {name}'"}],
            }],
            cwd=self.tmp,
            verify="off",
        )
        self.assertTrue(edit_res["success"], edit_res)
        self._assert_zero_swallowed("apply_edits")

    def test_proxy_and_session_happy_paths_record_zero_swallowed_errors(self):
        normalizer = PromptCacheNormalizer()
        tools = [
            {"name": "read_file", "description": "Read a file", "input_schema": {"type": "object", "properties": {}}},
            {"name": "write_file", "description": "Write a file", "input_schema": {"type": "object", "properties": {}}},
        ]
        msgs = [
            {"role": "user", "content": "Please inspect sample.py and check greet."},
            {"role": "tool", "tool_call_id": "c1", "content": "x = 1\n" * 40},
        ]
        normalizer.normalize_tools(tools)
        normalizer.normalize_messages(msgs)
        self._assert_zero_swallowed("cache_normalizer")

        compress_wire_tools(tools, session_id="gate-s1", record_metrics=False)
        self._assert_zero_swallowed("tool_compressor")

        compact_ingress_tool_results(msgs, session_id="gate-s1", frozen_from=0, record_metrics=False)
        self._assert_zero_swallowed("ingress_compactor")

        detect_and_nudge_loop([
            {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}]},
            {"role": "tool", "tool_call_id": "1", "content": "ok"},
        ])
        self._assert_zero_swallowed("loop_breaker")

        long_user = "Could you please kindly check auth.py? Thank you very much!"
        put_cached_prompt_replacement(long_user, "check auth.py")
        self.assertEqual(get_cached_prompt_replacement(long_user), "check auth.py")
        replay_historical_user_prompts(
            [
                {"role": "user", "content": long_user},
                {"role": "assistant", "content": "Checking."},
                {"role": "user", "content": "Continue."},
            ],
            unwrap_fn=lambda text: text,
        )
        self._assert_zero_swallowed("prompt_replay")

        gw = MCPGateway(
            servers={},
            catalog={"srv": {"tools": [{"name": "ping", "description": "Ping", "inputSchema": {"type": "object"}}]}},
            catalog_path=os.path.join(self.tmp, "catalog.json"),
        )
        resp = gw.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        self.assertIn("result", resp)
        self._assert_zero_swallowed("mcp_gateway")

        host_session.normalize_mcp_call("smart_read_file", {"path": "sample.py"})
        self._assert_zero_swallowed("host_session")

        report = session_audit.audit_recent_sessions(
            days=7,
            data_dir=self.tmp,
            db_path=self.db,
            proxy_log_path=os.path.join(self.tmp, "proxy.log"),
        )
        self.assertEqual(report["status"], "clean")
        self._assert_zero_swallowed("session_audit")


if __name__ == "__main__":
    unittest.main()
