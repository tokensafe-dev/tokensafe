"""Tests for v5.26.0 Phase 6: Compound MCP, Self-Healing Edits, rename_workspace, Delta Query & Adaptive Guard."""
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.batch_editor import _find_closest_line_hint
from tokensafe.mcp import _output_guard, protocol
from tokensafe.mcp_server import handle_tool_call
from tokensafe.tokenizer import count_tokens


class Phase6CompoundMcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_p6_")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.tmp,
                "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
                "TOKENSAFE_TESTS": "1",
                "TOKENSAFE_ADAPTIVE_GUARD": "1",
            },
        )
        self._env.start()
        _output_guard.set_adaptive_ctx_used_pct(None)
        protocol._clear_query_delta_cache()
        self.addCleanup(self._env.stop)
        self.addCleanup(_output_guard.set_adaptive_ctx_used_pct, None)
        self.addCleanup(protocol._clear_query_delta_cache)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_slim_apply_edits_schema_preserves_contracts(self):
        ae = next(t for t in protocol.TOOLS if t["name"] == "apply_edits")
        props = ae["inputSchema"]["properties"]["edits"]["items"]["properties"]
        hprops = props["hunks"]["items"]["properties"]
        self.assertEqual(hprops["target"]["type"], ["string", "array"])
        self.assertEqual(hprops["replacement"]["type"], ["string", "array"])
        self.assertEqual(props["op"]["enum"], ["delete", "move", "rename", "rename_workspace"])
        self.assertLess(count_tokens(json.dumps(ae)), 920)

    def test_adaptive_output_guard_scales_with_ctx_pct(self):
        _output_guard.set_adaptive_ctx_used_pct(20.0)
        self.assertEqual(_output_guard._effective_max_bytes(8800), 8800)
        _output_guard.set_adaptive_ctx_used_pct(60.0)
        self.assertEqual(_output_guard._effective_max_bytes(8800), 5200)
        _output_guard.set_adaptive_ctx_used_pct(85.0)
        self.assertEqual(_output_guard._effective_max_bytes(8800), 3400)

        # Enforce wire budget <= 3400 on high utilization even for smart_read_file
        big_text = "\n".join(f"line {i:04d}: payload_{i * 37}" for i in range(400))
        res = {"content": [{"type": "text", "text": big_text}]}
        high_out = _output_guard._cap_mcp_output_size(res, "smart_read_file", max_bytes=8800)
        self.assertLessEqual(len(high_out["content"][0]["text"].encode("utf-8")), 3400)

        with patch.dict(os.environ, {"TOKENSAFE_ADAPTIVE_GUARD": "0"}):
            self.assertEqual(_output_guard._effective_max_bytes(8800), 8800)

    def test_diagnose_miss_includes_self_healing_context_window(self):
        src = "\n".join(f"def fn_{i}(): return {i}" for i in range(1, 31))
        hint = _find_closest_line_hint("def fn_10(): return 999", src)
        self.assertIn("Context (L", hint)
        self.assertIn("10: def fn_10(): return 10", hint)

    def test_apply_edits_miss_registers_string_read_window_keys(self):
        from tokensafe.mcp import _shared

        target = os.path.join(self.tmp, "miss.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("\n".join(f"def fn_{i}(): return {i}" for i in range(1, 31)) + "\n")
        _shared._ensure_delivered_loaded()
        res = handle_tool_call(
            "apply_edits",
            {
                "root": self.tmp,
                "verify": "off",
                "edits": [{"path": "miss.py", "hunks": [{"target": "def fn_10(): return 999", "replacement": "def fn_10(): return 42"}]}],
            },
        )
        self.assertTrue(res.get("isError"), res)
        with _shared._LAST_READ_WINDOWS_LOCK:
            keys = list(_shared._LAST_READ_WINDOWS.keys())
        self.assertTrue(all(isinstance(k, str) for k in keys), keys)
        self.assertTrue(any(k.endswith(os.path.realpath(target)) for k in keys), keys)
        _shared._flush_delivered_snapshot()
        sid = _shared._delivered_session_id()
        snap_path = _shared._delivered_snapshot_path(sid)
        self.assertTrue(os.path.isfile(snap_path), snap_path)
        with open(snap_path, "r", encoding="utf-8") as fh:
            snap = json.load(fh)
        self.assertIn(os.path.realpath(target), snap.get("read_windows") or {})

    def test_rename_workspace_updates_declaring_file_and_importers(self):
        with open(os.path.join(self.tmp, "mod.py"), "w", encoding="utf-8") as fh:
            fh.write("def old_calc(x):\n    return x + 1\n")
        with open(os.path.join(self.tmp, "caller.py"), "w", encoding="utf-8") as fh:
            fh.write("from mod import old_calc\n\nVAL = old_calc(5)\n")
        res = handle_tool_call(
            "apply_edits",
            {
                "root": self.tmp,
                "verify": "off",
                "edits": [{"path": "mod.py", "op": "rename_workspace", "old": "old_calc", "new": "new_calc"}],
            },
        )
        self.assertNotIn("isError", res, res)
        with open(os.path.join(self.tmp, "mod.py"), "r", encoding="utf-8") as fh:
            self.assertIn("def new_calc", fh.read())
        with open(os.path.join(self.tmp, "caller.py"), "r", encoding="utf-8") as fh:
            ct = fh.read()
        self.assertIn("from mod import new_calc", ct)
        self.assertIn("VAL = new_calc(5)", ct)

    def test_smart_read_file_announces_mapped_test_file(self):
        os.makedirs(os.path.join(self.tmp, "tests"), exist_ok=True)
        with open(os.path.join(self.tmp, "calc.py"), "w", encoding="utf-8") as fh:
            fh.write("def add(a, b):\n    return a + b\n")
        with open(os.path.join(self.tmp, "tests", "test_calc.py"), "w", encoding="utf-8") as fh:
            fh.write("def test_add():\n    assert True\n")
        res = handle_tool_call("smart_read_file", {"path": "calc.py", "root": self.tmp, "with_tests": True})
        txt = res["content"][0]["text"]
        self.assertIn("// test: tests/test_calc.py", txt)
        self.assertIn("Mapped test skeleton: tests/test_calc.py", txt)

    def test_query_delta_cache_hits_and_invalidates_on_epoch_bump(self):
        payload = "x" * 900
        self.assertIsNone(protocol._check_query_delta("s1", "scoped_search", "abc", 0, payload))
        hit = protocol._check_query_delta("s1", "scoped_search", "abc", 0, payload)
        self.assertIsNotNone(hit)
        self.assertIn("unchanged scoped_search", hit)
        # Bumping epoch invalidates the hit
        self.assertIsNone(protocol._check_query_delta("s1", "scoped_search", "abc", 1, payload))

    def test_adapt_tools_strips_dict_when_no_i18n_dirs(self):
        with patch.object(protocol, "_workspace_root", return_value=self.tmp):
            adapted = protocol._adapt_tools_for_workspace(
                [{"name": "run_helper", "description": "sanitize|guard|dict|diff"}]
            )
        self.assertNotIn("dict", adapted[0]["description"])
        self.assertIn("guard", adapted[0]["description"])

    def test_query_delta_cache_scopes_by_workspace_and_schema_exposes_force_full(self):
        from tokensafe import mcp_server

        by_name = {t["name"]: t for t in protocol.TOOLS}
        for tool_name in ("scoped_search", "repo_map", "oumv"):
            props = by_name[tool_name]["inputSchema"]["properties"]
            self.assertEqual(props.get("force_full", {}).get("type"), "boolean", tool_name)

        ws_a = os.path.join(self.tmp, "ws_a")
        ws_b = os.path.join(self.tmp, "ws_b")
        for ws in (ws_a, ws_b):
            os.makedirs(os.path.join(ws, "src"), exist_ok=True)
            with open(os.path.join(ws, "src", "a.py"), "w", encoding="utf-8") as fh:
                lines = [f"DELTA_PROBE_{i} = '{'x' * 50}'" for i in range(25)]
                fh.write("\n".join(lines) + "\n")

        with patch.object(mcp_server, "_TOOLS_LISTED", True):
            first = handle_tool_call("scoped_search", {"query": "DELTA_PROBE", "path": "src", "root": ws_a})
            self.assertNotIn("unchanged scoped_search", first["content"][0]["text"])
            second = handle_tool_call("scoped_search", {"query": "DELTA_PROBE", "path": "src", "root": ws_a})
            self.assertIn("// [TS: unchanged scoped_search", second["content"][0]["text"])
            forced = handle_tool_call("scoped_search", {"query": "DELTA_PROBE", "path": "src", "root": ws_a, "force_full": True})
            self.assertNotIn("unchanged scoped_search", forced["content"][0]["text"])
            other_ws = handle_tool_call("scoped_search", {"query": "DELTA_PROBE", "path": "src", "root": ws_b})
            self.assertNotIn("unchanged scoped_search", other_ws["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
