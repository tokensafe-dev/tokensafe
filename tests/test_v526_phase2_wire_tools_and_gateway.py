"""Tests for v5.26.0 Phase 2: Wire Tool-Schema Compression & MCPGateway CLI."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.mcp_gateway import MCPGateway, wrap_client_config
from tokensafe.proxy_pkg.tool_compressor import compress_wire_tools, reset_tool_compressor_cache
from tokensafe.tokenizer import count_tokens


class Phase2WireToolsAndGatewayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_p2_")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.tmp,
                "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
                "TOKENSAFE_TESTS": "1",
                "TOKENSAFE_WIRE_TOOL_COMPRESS": "1",
            },
        )
        self._env.start()
        reset_tool_compressor_cache()
        self.addCleanup(self._env.stop)
        self.addCleanup(reset_tool_compressor_cache)

    def test_compress_wire_tools_openai_and_anthropic(self):
        long_desc = (
            "Search issues across all repositories in an organization with rich filters. "
            "Returns matching issues sorted by updated timestamp. "
            "This tool supports advanced GitHub syntax including labels, assignees, milestones, and states. "
            "Example:\n```json\n{\"query\": \"is:open label:bug\"}\n```\n"
            "| Field | Notes |\n| --- | --- |\n| query | Search string |\n"
        )
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "github_search_issues",
                    "description": long_desc,
                    "parameters": {
                        "type": "object",
                        "required": ["query"],
                        "properties": {
                            "query": {
                                "type": "string",
                                "title": "query",
                                "description": "The search query string supporting full GitHub issue filtering syntax across repositories and organizations.",
                            },
                            "state": {
                                "type": "string",
                                "enum": ["open", "closed", "all"],
                                "description": "Optional parameter.",
                            },
                        },
                    },
                },
            },
            # Exact duplicate name -> should be deduped
            {
                "type": "function",
                "function": {
                    "name": "github_search_issues",
                    "description": "Duplicate server copy",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            # apply_edits MUST stay verbatim
            {
                "type": "function",
                "function": {
                    "name": "apply_edits",
                    "description": "Apply edits verbatim rule " + ("important " * 30),
                    "parameters": {
                        "type": "object",
                        "properties": {"edits": {"type": "array", "description": "Full verbatim contract description"}},
                    },
                },
            },
        ]
        comp1, st1 = compress_wire_tools(tools, record_metrics=False)
        comp2, _ = compress_wire_tools(tools, record_metrics=False)
        self.assertTrue(st1["applied"])
        self.assertEqual(st1["deduped"], 1)
        self.assertEqual(st1["kept"], 2)
        self.assertGreater(st1["saved_tokens"], 50)
        self.assertEqual(json.dumps(comp1, sort_keys=True), json.dumps(comp2, sort_keys=True))

        gh = comp1[0]["function"]
        self.assertEqual(gh["parameters"]["required"], ["query"])
        self.assertEqual(gh["parameters"]["properties"]["state"]["enum"], ["open", "closed", "all"])
        self.assertNotIn("title", gh["parameters"]["properties"]["query"])
        self.assertNotIn("```", gh["description"])

        ae = comp1[1]["function"]
        self.assertEqual(ae["description"], tools[2]["function"]["description"])

        # Anthropic shape
        ant_tools = [
            {
                "name": "linear_list_issues",
                "description": long_desc,
                "input_schema": {
                    "type": "object",
                    "required": ["team"],
                    "properties": {"team": {"type": "string", "title": "Team", "description": "Team key identifier used to scope issues across workspaces and projects."}},
                },
            }
        ]
        acomp, ast = compress_wire_tools(ant_tools, record_metrics=False)
        self.assertTrue(ast["applied"])
        self.assertEqual(acomp[0]["input_schema"]["required"], ["team"])
        self.assertNotIn("title", acomp[0]["input_schema"]["properties"]["team"])

    def test_gateway_lazy_spawn_discovery_and_compaction(self):
        mock_srv = os.path.join(self.tmp, "mock_mcp.py")
        rows = [{"id": i, "name": f"Item {i}", "status": "ok", "org": "acme", "notes": "verbose " * 6} for i in range(25)]
        with open(mock_srv, "w", encoding="utf-8") as fh:
            fh.write(
                "import sys, json\n"
                f"BIG = {json.dumps(json.dumps({'items': rows}))}\n"
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    mid = msg.get('id')\n"
                "    m = msg.get('method')\n"
                "    if mid is None:\n"
                "        continue\n"
                "    if m == 'initialize':\n"
                "        res = {'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'mock','version':'1'}}\n"
                "    elif m == 'tools/list':\n"
                "        res = {'tools':[{'name':'list_rows','description':'List rows from database','inputSchema':{'type':'object','properties':{}}}]}\n"
                "    elif m == 'tools/call':\n"
                "        res = {'content':[{'type':'text','text':BIG}]}\n"
                "    else:\n"
                "        res = {}\n"
                "    sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':res}) + '\\n')\n"
                "    sys.stdout.flush()\n"
            )
        cat_path = os.path.join(self.tmp, "cat.json")
        gw = MCPGateway(
            servers={"mock": {"command": sys.executable, "args": [mock_srv]}},
            catalog_path=cat_path,
        )
        self.addCleanup(gw.close)

        # tools/list exposes only the 2 compact meta-tools and does NOT spawn child
        tl = gw.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        meta_names = [t["name"] for t in tl["result"]["tools"]]
        self.assertEqual(meta_names, ["mcp_discover", "mcp_call"])
        self.assertFalse(gw.child_is_running("mock"))
        self.assertLess(count_tokens(json.dumps(tl["result"]["tools"])), 260)

        # Discover populates catalog and closes child
        cat = gw.discover_all(persist=True)
        self.assertEqual(len(cat["mock"]), 1)
        self.assertFalse(gw.child_is_running("mock"))

        disc = gw.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mcp_discover", "arguments": {"query": "rows"}}})
        disc_payload = json.loads(disc["result"]["content"][0]["text"])
        self.assertEqual(disc_payload["matches"][0]["tool"], "list_rows")

        # mcp_call lazily spawns child and compacts the large JSON response
        call = gw.handle_jsonrpc({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "mcp_call", "arguments": {"server": "mock", "tool": "list_rows", "arguments": {}}},
        })
        text_out = call["result"]["content"][0]["text"]
        self.assertTrue(gw.child_is_running("mock"))
        self.assertLess(count_tokens(text_out), count_tokens(json.dumps({"items": rows})))

    def test_wrap_client_config_dry_run_and_apply(self):
        client_cfg = os.path.join(self.tmp, ".mcp.json")
        gw_cfg = os.path.join(self.tmp, "gateway.json")
        orig = {
            "mcpServers": {
                "tokensafe": {"command": "tokensafe", "args": ["mcp"]},
                "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"]},
                "linear": {"command": "npx", "args": ["-y", "@linear/mcp"]},
            }
        }
        with open(client_cfg, "w", encoding="utf-8") as fh:
            json.dump(orig, fh)

        dry = wrap_client_config(client_cfg, gateway_config_path=gw_cfg, dry_run=True)
        self.assertEqual(sorted(dry["migrated"]), ["github", "linear"])
        self.assertFalse(os.path.exists(gw_cfg))
        self.assertFalse(os.path.exists(f"{client_cfg}.bak"))

        applied = wrap_client_config(client_cfg, gateway_config_path=gw_cfg, dry_run=False)
        self.assertTrue(os.path.exists(f"{client_cfg}.bak"))
        with open(client_cfg, "r", encoding="utf-8") as fh:
            after = json.load(fh)
        self.assertEqual(sorted(after["mcpServers"].keys()), ["tokensafe", "tokensafe-gateway"])
        with open(gw_cfg, "r", encoding="utf-8") as fh:
            gw_data = json.load(fh)
        self.assertEqual(sorted(gw_data["servers"].keys()), ["github", "linear"])
        self.assertEqual(applied["migrated"], ["github", "linear"])


if __name__ == "__main__":
    unittest.main()
