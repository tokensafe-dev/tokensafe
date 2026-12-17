"""Cross-tool deduplication: only a body read may seed a body pointer.

`oumv observe` attaches the same skeleton the read path returns, so it seeds the
cache. `oumv brief` returns signatures and `oumv index` returns match rows;
neither may make a later body read answer with a pointer.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe.graph_engine import CodeGraph, GraphEngine
from tokensafe.oumv_gateway import OUMVGateway


def _large_module():
    lines = []
    for i in range(26):
        lines.append(f"def handler_{i}(x):")
        lines.append(f"    # padding {i}")
        lines.extend(f"    y{i}_{j} = x + {j}" for j in range(8))
        lines.append(f"    return y{i}_7")
    return "\n".join(lines) + "\n"


class CrossToolDedupTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_xtool_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_xtool_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.data,
            "TOKENSAFE_DB_PATH": os.path.join(self.data, "metrics.db"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.pointers = patch.object(mcp, "_TOOLS_LISTED", True)
        self.pointers.start()
        self.addCleanup(self.pointers.stop)
        self.endpoints = patch.object(OUMVGateway, "get_endpoints", return_value=(None, None))
        self.endpoints.start()
        self.addCleanup(self.endpoints.stop)
        self.marker = patch.object(OUMVGateway, "mark_oumv_used", lambda *a, **k: None)
        self.marker.start()
        self.addCleanup(self.marker.stop)
        mcp._IN_PROCESS_DELIVERED.clear()
        self.addCleanup(mcp._IN_PROCESS_DELIVERED.clear)

    def _write(self, name, body):
        path = os.path.join(self.ws, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        return path

    def _read(self, path, **extra):
        args = {"path": path}
        args.update(extra)
        return mcp.handle_tool_call("smart_read_file", args)["content"][0]["text"]

    def test_brief_never_creates_a_body_pointer(self):
        path = self._write("big.py", _large_module())
        # brief answers {status: warming} on a cold graph (c4feccc); warm it the
        # way a workspace that the agent has already opened would be.
        GraphEngine.get_instance(self.ws)
        raw = mcp.handle_tool_call("oumv", {
            "action": "brief",
            "path": path,
            "workspace_dir": self.ws,
        })
        brief = json.loads(raw["content"][0]["text"])
        self.assertTrue(brief.get("targetResolved"), brief)

        # A brief delivers signatures, not the body: a later read must not claim
        # the model already saw text that only a skeleton covered.
        body = self._read(path)
        self.assertNotIn("Pointer Hit", body)
        self.assertIn("handler_25", body)

    def test_index_delivers_signatures_and_never_seeds_a_body_pointer(self):
        path = self._write("big.py", _large_module())
        GraphEngine.get_instance(self.ws)

        res = OUMVGateway.index("handler_0", workspace_dir=self.ws)
        self.assertEqual(res["provenance"], "static-graph")
        self.assertTrue(res["matches"])
        self.assertEqual(mcp._IN_PROCESS_DELIVERED, {})

        text = self._read(path)
        self.assertNotIn("Pointer Hit", text)
        self.assertIn("handler_25", text)

    def test_session_context_remembers_and_recalls(self):
        raw = mcp.handle_tool_call("session_context", {
            "action": "remember",
            "kind": "decision",
            "text": "The Go API is the contract",
            "files": ["pkg/config/config.go"],
            "why": "the gateway already parses it",
            "author": "user",
            "workspace_dir": self.ws,
        })
        stored = json.loads(raw["content"][0]["text"])
        self.assertTrue(stored.get("ok"), stored)
        self.assertEqual(stored["entry"]["author"], "user")
        self.assertEqual(stored["entry"]["why"], "the gateway already parses it")

        raw = mcp.handle_tool_call("session_context", {
            "action": "recall",
            "query": "contract",
            "workspace_dir": self.ws,
        })
        recalled = json.loads(raw["content"][0]["text"])
        self.assertEqual(len(recalled["decisions"]), 1)
        self.assertIn("contract", recalled["decisions"][0]["text"])
        self.assertEqual(recalled["decisions"][0]["author"], "user")

        raw = mcp.handle_tool_call("session_context", {
            "action": "forget",
            "id": recalled["decisions"][0]["id"],
            "workspace_dir": self.ws,
        })
        self.assertTrue(json.loads(raw["content"][0]["text"])["ok"])

    def test_a_graph_scan_keeps_the_text_corpus_in_the_same_index(self):
        path = self._write("big.py", _large_module())
        graph = CodeGraph(self.ws, use_disk_cache=True)
        graph.scan()

        from tokensafe.context_index import ContextIndex
        from tokensafe.fts_index import CodeFTSIndex

        index = ContextIndex(self.ws)
        self.assertEqual(index.db_path, graph._cache_path())
        fts = CodeFTSIndex(self.ws)
        self.assertEqual(fts.db_path, graph._cache_path())
        self.assertTrue(fts.search("handler_25"))
        self.assertFalse(fts.search("nothing_this_name_exists"))

        with open(path, "a", encoding="utf-8") as handle:
            handle.write("def brand_new_symbol():\n    return 1\n")
        graph.scan()

        self.assertTrue(fts.search("brand_new_symbol"))


if __name__ == "__main__":
    unittest.main()
