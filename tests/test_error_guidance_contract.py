import os
import tempfile
import unittest

from tokensafe.mcp import protocol
from tokensafe.mcp._shared import _guidance_response, _input_error, _is_guidance_result


class TestErrorGuidanceContract(unittest.TestCase):
    def test_guidance_response_is_success_shaped(self):
        res = _guidance_response(
            "oumv_status",
            "runtime disconnected",
            next_action="use explore(query=...) statically",
            retry_example={"query": "main"},
            code="OUMV_UNAVAILABLE",
        )
        self.assertFalse(res["isError"])
        self.assertTrue(_is_guidance_result(res))
        text = res["content"][0]["text"]
        self.assertIn("OUMV_UNAVAILABLE", text)
        self.assertIn("Next:", text)
        self.assertIn("Example:", text)

    def test_input_error_remains_hard_error(self):
        res = _input_error("apply_edits", "bad hunk", fix="pass array")
        self.assertTrue(res["isError"])
        self.assertFalse(_is_guidance_result(res))

    def test_missing_file_on_smart_read_file_keeps_input_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = protocol.handle_tool_call(
                "smart_read_file",
                {"path": "does_not_exist.py", "root": tmp},
            )
            self.assertTrue(res.get("isError"), res)

    def test_explore_no_matching_symbol_returns_guidance_not_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "mod.py"), "w", encoding="utf-8") as f:
                f.write("def hello():\n    return 1\n")
            res = protocol.handle_tool_call(
                "explore",
                {"query": "definitely_no_such_symbol_xyz", "root": tmp},
            )
            self.assertFalse(res.get("isError"), res)
            self.assertTrue(_is_guidance_result(res))

    def test_explore_empty_query_returns_guidance(self):
        res = protocol.handle_tool_call("explore", {"query": ""})
        self.assertFalse(res.get("isError"), res)
        self.assertIn("INVALID_QUERY", res["content"][0]["text"])

    def test_sensitive_read_remains_blocked_with_is_error_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, ".env")
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("SECRET=123\n")
            res = protocol.handle_tool_call("smart_read_file", {"path": env_path, "root": tmp})
            self.assertTrue(res.get("isError"), res)

    def test_ultra_lean_profile_aliases_to_lean(self):
        from tokensafe import mcp_proxy
        saved = os.environ.get("TOKENSAFE_MCP_PROFILE")
        os.environ["TOKENSAFE_MCP_PROFILE"] = "ultra-lean"
        try:
            self.assertEqual(protocol._tool_profile(), "lean")
        finally:
            if saved is None:
                os.environ.pop("TOKENSAFE_MCP_PROFILE", None)
            else:
                os.environ["TOKENSAFE_MCP_PROFILE"] = saved
        self.assertEqual(
            sorted(protocol._LEAN_TOOL_NAMES),
            ["apply_edits", "oumv", "scoped_search", "smart_read_file"],
        )
        sample = [{"name": n} for n in ("explore", "smart_read_file", "scoped_search", "apply_edits", "oumv", "session_context")]
        filtered = mcp_proxy._filter_tools_list(sample, "ultra-lean")
        self.assertEqual(sorted(t["name"] for t in filtered), sorted(mcp_proxy.LEAN_PROFILE_TOOLS))


if __name__ == "__main__":
    unittest.main()
