import os
import tempfile
import unittest

from tokensafe.graph.explore import explore_codebase, extract_query_terms
from tokensafe.mcp import protocol
from tokensafe.mcp._shared import _LAST_READ_WINDOWS


class TestExplore(unittest.TestCase):
    def test_extract_query_terms_handles_identifiers_and_paths(self):
        terms = extract_query_terms("how does AuthService call save_session in src/auth.py")
        self.assertIn("AuthService", terms["symbols"])
        self.assertIn("save_session", terms["symbols"])
        self.assertIn("src/auth.py", terms["paths"])

    def test_explore_returns_numbered_source_and_call_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "billing.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def charge_card(amount):\n"
                    "    return amount * 100\n"
                )
            with open(os.path.join(tmp, "checkout.py"), "w", encoding="utf-8") as f:
                f.write(
                    "from billing import charge_card\n\n"
                    "def submit_order(total):\n"
                    "    return charge_card(total)\n"
                )

            res = explore_codebase(tmp, "submit_order charge_card", budget_bytes=8000)
            self.assertTrue(res["found"])
            self.assertIn("submit_order", res["text"])
            self.assertIn("charge_card", res["text"])
            self.assertIn("\t", res["text"])
            self.assertTrue(len(res["delivered_windows"]) >= 1)

            # MCP handler registers delivered read windows for follow-up apply_edits.
            mcp_res = protocol.handle_tool_call("explore", {"query": "submit_order", "root": tmp})
            self.assertFalse(mcp_res.get("isError"), mcp_res)
            self.assertIn("submit_order", mcp_res["content"][0]["text"])
            self.assertTrue(any("checkout.py" in k for k in _LAST_READ_WINDOWS))

    def test_explore_reports_dynamic_boundaries_when_disconnected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "runner.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def dispatch_action(obj, name):\n"
                    "    fn = getattr(obj, name)\n"
                    "    return fn()\n"
                )
            with open(os.path.join(tmp, "target.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def handle_save():\n"
                    "    return True\n"
                )
            res = explore_codebase(tmp, "dispatch_action handle_save")
            self.assertTrue(res["found"])
            self.assertTrue(len(res["dynamic_boundaries"]) >= 1)
            self.assertIn("Dynamic-dispatch boundaries", res["text"])

    def test_explore_finds_module_constants_direct_path_and_blocks_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "config.py"), "w", encoding="utf-8") as f:
                f.write(
                    "GATES = [\n"
                    "    ('schema_share', 0.15),\n"
                    "    ('verify_wall', 0.20),\n"
                    "]\n"
                    "\n"
                    "def pad_fn():\n"
                    "    return 'x' * 100\n"
                )
            with open(os.path.join(tmp, ".env"), "w", encoding="utf-8") as f:
                f.write("API_KEY=secret\n")
            const_res = explore_codebase(tmp, "GATES")
            self.assertTrue(const_res["found"])
            self.assertIn("0.15", const_res["text"])
            self.assertLessEqual(len(const_res["text"].encode("utf-8")), 4_000)

            range_res = protocol.handle_tool_call("explore", {"path": "config.py", "start_line": 1, "end_line": 3, "root": tmp})
            self.assertFalse(range_res.get("isError"), range_res)
            self.assertIn("1\tGATES = [", range_res["content"][0]["text"])

            env_res = protocol.handle_tool_call("explore", {"path": ".env", "root": tmp})
            self.assertTrue(env_res.get("isError"), env_res)

    def test_explore_emits_oumv_hint_only_for_supported_stack_once(self):
        from tokensafe.mcp import _shared, read_tools

        saved_shown = set(read_tools._OUMV_READ_HINT_SHOWN)
        saved_used = set(_shared._OUMV_USED_SESSIONS)
        read_tools._OUMV_READ_HINT_SHOWN.clear()
        _shared._OUMV_USED_SESSIONS.clear()
        try:
            with tempfile.TemporaryDirectory() as py_tmp:
                with open(os.path.join(py_tmp, "util.py"), "w", encoding="utf-8") as f:
                    f.write("def helper_fn():\n    return 42\n")
                py_res = protocol.handle_tool_call("explore", {"query": "helper_fn", "root": py_tmp})
                self.assertFalse(py_res.get("isError"), py_res)
                self.assertNotIn("ℹ️ OUMV", py_res["content"][0]["text"])

            with tempfile.TemporaryDirectory() as react_tmp:
                with open(os.path.join(react_tmp, "package.json"), "w", encoding="utf-8") as f:
                    f.write('{"name": "demo", "dependencies": {"react": "^18.0.0"}, "devDependencies": {"vite": "^5.0.0"}}\n')
                src_dir = os.path.join(react_tmp, "src")
                os.makedirs(src_dir, exist_ok=True)
                with open(os.path.join(src_dir, "App.tsx"), "w", encoding="utf-8") as f:
                    f.write("export function App() {\n  return <div>Hello</div>;\n}\n")

                first = protocol.handle_tool_call("explore", {"query": "App", "root": react_tmp})
                self.assertFalse(first.get("isError"), first)
                self.assertIn("ℹ️ OUMV", first["content"][0]["text"])
                self.assertIn("oumv(action=", first["content"][0]["text"])

                second = protocol.handle_tool_call("explore", {"query": "App", "root": react_tmp})
                self.assertFalse(second.get("isError"), second)
                self.assertNotIn("ℹ️ OUMV", second["content"][0]["text"])
        finally:
            read_tools._OUMV_READ_HINT_SHOWN.clear()
            read_tools._OUMV_READ_HINT_SHOWN.update(saved_shown)
            _shared._OUMV_USED_SESSIONS.clear()
            _shared._OUMV_USED_SESSIONS.update(saved_used)

    def test_scoped_search_emits_oumv_hint_only_for_supported_stack_once(self):
        from tokensafe.mcp import _shared, read_tools

        saved_shown = set(read_tools._OUMV_READ_HINT_SHOWN)
        saved_used = set(_shared._OUMV_USED_SESSIONS)
        read_tools._OUMV_READ_HINT_SHOWN.clear()
        _shared._OUMV_USED_SESSIONS.clear()
        try:
            with tempfile.TemporaryDirectory() as py_tmp:
                with open(os.path.join(py_tmp, "util.py"), "w", encoding="utf-8") as f:
                    f.write("def helper_fn():\n    return 42\n")
                py_res = protocol.handle_tool_call("scoped_search", {"query": "helper_fn", "root": py_tmp})
                self.assertFalse(py_res.get("isError"), py_res)
                self.assertNotIn("ℹ️ OUMV", py_res["content"][0]["text"])

            with tempfile.TemporaryDirectory() as react_tmp:
                with open(os.path.join(react_tmp, "package.json"), "w", encoding="utf-8") as f:
                    f.write('{"name": "demo", "dependencies": {"react": "^18.0.0"}, "devDependencies": {"vite": "^5.0.0"}}\n')
                src_dir = os.path.join(react_tmp, "src")
                os.makedirs(src_dir, exist_ok=True)
                with open(os.path.join(src_dir, "App.tsx"), "w", encoding="utf-8") as f:
                    f.write("export function App() {\n  return <div>Hello</div>;\n}\n")

                first = protocol.handle_tool_call("scoped_search", {"query": "App", "root": react_tmp})
                self.assertFalse(first.get("isError"), first)
                self.assertIn("ℹ️ OUMV", first["content"][0]["text"])
                self.assertIn("oumv(action=", first["content"][0]["text"])

                second = protocol.handle_tool_call("scoped_search", {"query": "App", "root": react_tmp})
                self.assertFalse(second.get("isError"), second)
                self.assertNotIn("ℹ️ OUMV", second["content"][0]["text"])

                read_tools._OUMV_READ_HINT_SHOWN.clear()
                batch_first = protocol.handle_tool_call("scoped_search", {"queries": [{"query": "App"}], "root": react_tmp})
                self.assertFalse(batch_first.get("isError"), batch_first)
                self.assertIn("ℹ️ OUMV", batch_first["content"][0]["text"])
                batch_second = protocol.handle_tool_call("scoped_search", {"queries": [{"query": "App"}], "root": react_tmp})
                self.assertFalse(batch_second.get("isError"), batch_second)
                self.assertNotIn("ℹ️ OUMV", batch_second["content"][0]["text"])
        finally:
            read_tools._OUMV_READ_HINT_SHOWN.clear()
            read_tools._OUMV_READ_HINT_SHOWN.update(saved_shown)
            _shared._OUMV_USED_SESSIONS.clear()
            _shared._OUMV_USED_SESSIONS.update(saved_used)


if __name__ == "__main__":
    unittest.main()
