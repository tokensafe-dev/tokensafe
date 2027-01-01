import os
import json
import shutil
import tempfile
import unittest

from tokensafe.mcp_proxy import fold_tool_text, compact_mcp_response
from tokensafe.mcp_config_manager import MCPConfigManager
from tokensafe.stash import retrieve_block


class TestMCPProxy(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="tokensafe_mcp_proxy_test_")
        self.old_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self.test_dir

    def tearDown(self):
        if self.old_data_dir is not None:
            os.environ["TOKENSAFE_DATA_DIR"] = self.old_data_dir
        else:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_fold_tool_text_short(self):
        short = "This is a short response."
        folded, was_folded = fold_tool_text(short)
        self.assertFalse(was_folded)
        self.assertEqual(folded, short)

    def test_fold_tool_text_long(self):
        long_text = "\n".join([f"Line {i}: some detailed logs or api response payload content" for i in range(100)])
        self.assertGreater(len(long_text), 1500)
        folded, was_folded = fold_tool_text(long_text, tool_name="github_search")
        self.assertTrue(was_folded)
        self.assertIn("folded by TokenSafe MCP Proxy", folded)
        self.assertIn("[TokenSafe folded: #", folded)

        # Retrieve stashed content
        restored = retrieve_block(folded)
        self.assertEqual(restored, long_text)

    def test_expand_result_is_not_refolded(self):
        long_text = "x" * 20000
        response = {
            "jsonrpc": "2.0",
            "id": 7,
            "result": {"content": [{"type": "text", "text": long_text}]},
        }
        self.assertIs(compact_mcp_response(response, tool_name="expand_ref"), response)
        self.assertIs(
            compact_mcp_response(response, tool_name="run_helper", tool_args={"action": "expand"}),
            response,
        )
        # A normal oversized result is still folded.
        folded = compact_mcp_response(response, tool_name="github_search")
        self.assertNotEqual(folded["result"]["content"][0]["text"], long_text)

    def test_a_short_reply_has_its_secrets_masked(self):
        secret = "sk-ant-api03-" + "Z" * 90
        reply = {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": f"key {secret}"},
                        {"type": "resource", "resource": {"uri": "file:///a", "text": secret}}],
            "structuredContent": {"items": [{"key": secret, "n": 1}]}}}
        out = compact_mcp_response(reply, tool_name="get_env")
        self.assertNotIn("Z" * 20, str(out))
        self.assertEqual(out["result"]["structuredContent"]["items"][0]["n"], 1)
        self.assertEqual(out["result"]["content"][1]["resource"]["uri"], "file:///a")
        clean = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "ok"}],
                                                     "structuredContent": {"a": ["ok"]}}}
        self.assertIs(compact_mcp_response(clean, tool_name="get_env"), clean)

    def test_compact_mcp_response(self):
        long_text = "\n".join([f"Item {i}: data record with keys and metadata values" for i in range(80)])
        req_resp = {
            "jsonrpc": "2.0",
            "id": 42,
            "result": {
                "content": [
                    {"type": "text", "text": long_text}
                ]
            }
        }
        compacted = compact_mcp_response(req_resp)
        compacted_text = compacted["result"]["content"][0]["text"]
        self.assertIn("folded by TokenSafe MCP Proxy", compacted_text)

    def _catalog(self, n=60):
        lines = ["export const demo = {"]
        for i in range(n):
            lines.append(f"  key{i}: 'Sentence number {i} with enough words to matter.',")
        lines.append("}")
        return "\n".join(lines)

    def test_catalog_result_gets_digest_not_head_tail(self):
        catalog = self._catalog()
        folded, was_folded = fold_tool_text(catalog, tool_name="read_file")
        self.assertTrue(was_folded)
        # A digest, not the generic head/tail window: the middle is the payload.
        self.assertIn("[TokenSafe Catalog Digest:", folded)
        self.assertNotIn("folded by TokenSafe MCP Proxy", folded)
        self.assertEqual(retrieve_block(folded), catalog)

    def test_tools_list_filtered_only_for_tokensafe_server(self):
        from unittest.mock import patch
        tools = [{"name": n} for n in (
            "smart_read_file", "scoped_search", "apply_edits", "repo_map",
            "session_context", "oumv", "run_helper", "legacy_extra",
        )]
        resp = {"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}}

        with patch.dict(os.environ, {"TOKENSAFE_MCP_PROFILE": ""}, clear=False):
            filtered = compact_mcp_response(resp, toolsafe_server=True)
            names = {t["name"] for t in filtered["result"]["tools"]}
            self.assertEqual(len(names), 7)
            self.assertNotIn("legacy_extra", names)

            # A third-party server's tool list must never be rewritten.
            untouched = compact_mcp_response(resp, toolsafe_server=False)
            self.assertEqual(untouched, resp)

            with patch.dict(os.environ, {"TOKENSAFE_MCP_PROFILE": "lean"}, clear=False):
                lean = compact_mcp_response(resp, toolsafe_server=True)
                self.assertEqual({t["name"] for t in lean["result"]["tools"]},
                                 {"smart_read_file", "scoped_search", "apply_edits", "oumv"})

            with patch.dict(os.environ, {"TOKENSAFE_MCP_PROFILE": "full"}, clear=False):
                full = compact_mcp_response(resp, toolsafe_server=True)
                self.assertEqual(full, resp)

            # TOKENSAFE_TOOL_PROFILE is an alias; the canonical name wins when both are set.
            with patch.dict(os.environ, {"TOKENSAFE_TOOL_PROFILE": "lean"}, clear=False):
                aliased = compact_mcp_response(resp, toolsafe_server=True)
                self.assertEqual({t["name"] for t in aliased["result"]["tools"]},
                                 {"smart_read_file", "scoped_search", "apply_edits", "oumv"})
            with patch.dict(os.environ, {"TOKENSAFE_MCP_PROFILE": "full",
                                         "TOKENSAFE_TOOL_PROFILE": "lean"}, clear=False):
                self.assertEqual(compact_mcp_response(resp, toolsafe_server=True), resp)
    def test_profile_tool_lists_match_mcp_server(self):
        from tokensafe import mcp_proxy, mcp_server
        declared = {t["name"] for t in mcp_server.TOOLS}
        self.assertEqual(mcp_proxy.DEFAULT_PROFILE_TOOLS, declared)
        self.assertEqual(mcp_proxy.LEAN_PROFILE_TOOLS, set(mcp_server._LEAN_TOOL_NAMES))

    def test_config_candidates_cover_all_supported_hosts(self):
        from tokensafe import mcp_config_manager
        names = " ".join(name for name, _path in mcp_config_manager.CONFIG_CANDIDATES).lower()
        for host in ("antigravity", "zcode", "copilot", "kimi", "cline", "roo"):
            self.assertIn(host, names)

    def test_mcp_config_manager_wrap_unwrap(self):
        cfg_file = os.path.join(self.test_dir, "test_mcp.json")
        initial = {
            "mcpServers": {
                "github": {
                    "command": "npx",
                    "args": ["-y", "@modelcontextprotocol/server-github"]
                }
            }
        }
        with open(cfg_file, "w", encoding="utf-8") as f:
            json.dump(initial, f)

        # Wrap
        ok = MCPConfigManager.wrap_server(cfg_file, "github")
        self.assertTrue(ok)

        with open(cfg_file, "r", encoding="utf-8") as f:
            wrapped = json.load(f)

        s_def = wrapped["mcpServers"]["github"]
        self.assertIn("_tokensafe_orig", s_def)
        self.assertEqual(s_def["_tokensafe_orig"]["command"], "npx")
        self.assertIn("mcp-proxy", " ".join(s_def["args"]))

        # Unwrap
        ok_unwrap = MCPConfigManager.unwrap_server(cfg_file, "github")
        self.assertTrue(ok_unwrap)

        with open(cfg_file, "r", encoding="utf-8") as f:
            unwrapped = json.load(f)

        s_unwrapped = unwrapped["mcpServers"]["github"]
        self.assertNotIn("_tokensafe_orig", s_unwrapped)
        self.assertEqual(s_unwrapped["command"], "npx")
        self.assertEqual(s_unwrapped["args"], ["-y", "@modelcontextprotocol/server-github"])


if __name__ == "__main__":
    unittest.main()
