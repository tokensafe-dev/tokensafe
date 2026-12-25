"""Phase 3 tests: compact MCP schema budget, adaptive oumv, MCP multiplexer & safe-default tool pruner."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.mcp.schemas import COMPACT_TOOLS, TOOLS
from tokensafe.mcp_proxy import GATEWAY_META_TOOLS, MCPMultiplexer
from tokensafe.tokenizer import count_tokens
from tokensafe import tool_pruner


class TestPhase3SchemaAndMultiplexer(unittest.TestCase):
    def test_compact_tools_massively_smaller_than_default(self):
        default_tok = count_tokens(json.dumps(TOOLS, ensure_ascii=False))
        compact_tok = count_tokens(json.dumps(COMPACT_TOOLS, ensure_ascii=False))
        self.assertLess(compact_tok, 480, f"COMPACT_TOOLS too large: {compact_tok} tokens")
        self.assertLess(compact_tok, default_tok * 0.45)

    def test_mcp_multiplexer_discover_and_savings(self):
        catalog = {
            "github": [
                {"name": f"gh_action_{i}", "description": f"Performs GitHub operation {i} on pull requests and issues",
                 "inputSchema": {"type": "object", "properties": {"repo": {"type": "string"}, "num": {"type": "integer"}}}}
                for i in range(25)
            ],
            "linear": [
                {"name": "list_issues", "description": "List Linear issues in a team", "inputSchema": {"type": "object", "properties": {"team": {"type": "string"}}}}
            ],
        }
        savings = MCPMultiplexer.estimate_schema_savings(catalog)
        self.assertGreater(savings["saved_tokens"], savings["raw_tokens"] * 0.70)
        self.assertLess(count_tokens(json.dumps(GATEWAY_META_TOOLS)), 260)

        mux = MCPMultiplexer(catalog=catalog, invoker=lambda s, t, a: {"content": [{"type": "text", "text": f"{s}:{t}:{a}"}]})
        found = mux.discover("linear issues")
        self.assertEqual(found["matches"][0]["server"], "linear")
        self.assertEqual(found["matches"][0]["tool"], "list_issues")
        res = mux.call_tool("linear", "list_issues", {"team": "ENG"})
        self.assertIn("linear:list_issues", res["content"][0]["text"])

    def test_safe_default_tool_pruner_respects_foreign_threshold(self):
        with tempfile.TemporaryDirectory() as td:
            state_p = os.path.join(td, "prune.json")
            with patch("tokensafe.tool_pruner._state_path", return_value=state_p), \
                 patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TOKENSAFE_TOOL_PRUNING", None)
                # <= 12 foreign tools: safe mode MUST NOT prune
                small_pool = [{"name": "smart_read_file", "description": "read"}] + [
                    {"name": f"foreign_{i}", "description": "desc"} for i in range(8)
                ]
                sub, meta = tool_pruner.select_subset(small_pool, [{"role": "user", "content": "fix bug"}])
                self.assertIsNone(sub)
                self.assertEqual(meta["reason"], "foreign<=threshold")

                # > 12 foreign tools: safe mode prunes foreign tools while keeping TokenSafe & host core tools
                large_pool = [
                    {"name": "smart_read_file", "description": "read"},
                    {"name": "Bash", "description": "run shell"},
                ] + [
                    {"name": f"foreign_tool_{i}", "description": f"handles billing invoice {i}" if i == 3 else f"misc {i}"}
                    for i in range(25)
                ]
                sub2, meta2 = tool_pruner.select_subset(large_pool, [{"role": "user", "content": "fix billing invoice"}])
                self.assertIsNotNone(sub2)
                self.assertIn("smart_read_file", sub2)
                self.assertIn("Bash", sub2)
                self.assertIn("foreign_tool_3", sub2)
                self.assertLess(len(sub2), len(large_pool))

                # record_prune_miss restores a missed tool
                tool_pruner.record_prune_miss(meta2["session_key"], "foreign_tool_24")
                sub3, _ = tool_pruner.select_subset(large_pool, [{"role": "user", "content": "fix billing invoice"}])
                self.assertIn("foreign_tool_24", sub3)


if __name__ == "__main__":
    unittest.main()
