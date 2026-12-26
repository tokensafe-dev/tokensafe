"""Read/edit upgrades: if_modified_since, fuzzy block hints, importer view."""

import os
import tempfile
import unittest
from datetime import datetime
from unittest import mock

from tokensafe.batch_editor import _find_closest_line_hint
from tokensafe.graph_engine import CodeGraph


class TestIfModifiedSince(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        from tokensafe.mcp import _shared
        self.addCleanup(_shared._flush_delivered_snapshot)
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.tmp.name, "data")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.path = os.path.join(self.tmp.name, "sample.py")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("def hello():\n    return 42\n")
        self.mtime = os.path.getmtime(self.path)

    def _call(self, args):
        from tokensafe.mcp_server import handle_tool_call

        result = handle_tool_call("smart_read_file", args)
        return result["content"][0]["text"]

    def test_unchanged_file_returns_a_one_line_stub(self):
        iso = datetime.fromtimestamp(self.mtime).isoformat(timespec="seconds")
        text = self._call({"path": self.path, "if_modified_since": iso})
        self.assertIn("[TS: unchanged]", text)
        self.assertIn("sample.py", text)
        self.assertNotIn("def hello", text)

    def test_stale_timestamp_still_returns_content(self):
        iso = datetime.fromtimestamp(self.mtime - 3600).isoformat(timespec="seconds")
        text = self._call({"path": self.path, "if_modified_since": iso})
        self.assertIn("def hello", text)

    def test_explicit_range_bypasses_the_stub(self):
        iso = datetime.fromtimestamp(self.mtime).isoformat(timespec="seconds")
        text = self._call({"path": self.path, "if_modified_since": iso, "start_line": 1, "end_line": 2})
        self.assertIn("def hello", text)


class TestFuzzyBlockHint(unittest.TestCase):
    def test_multiline_near_miss_names_the_block_range(self):
        content = "\n".join([
            "def alpha():",
            "    return 1",
            "",
            "def beta():",
            "    value = compute()",
            "    return value",
            "",
            "def gamma():",
            "    return 3",
        ])
        target = "def beta():\n    value = compute2()\n    return value"
        hint = _find_closest_line_hint(target, content)
        self.assertIn("lines 4-6", hint)
        self.assertIn("start_line=4", hint)
        self.assertIn("end_line=6", hint)
        # Only the differing lines are echoed (v5.8.0), never the whole block.
        self.assertIn("-    value = compute2()", hint)
        self.assertIn("+    value = compute()", hint)
        self.assertNotIn("def beta", hint)

    def test_unrelated_target_reports_no_match(self):
        hint = _find_closest_line_hint("completely unrelated text", "alpha\nbeta\ngamma")
        self.assertIn("not found", hint)


class TestImportersView(unittest.TestCase):
    def test_direct_importers_and_imports(self):
        graph = CodeGraph(tempfile.gettempdir())
        graph.edges["file:src/a.py"] = {"file:src/b.py", "call:helper"}
        graph.rev_edges["file:src/a.py"] = {"file:src/c.py"}
        graph.file_symbols["src/a.py"] = ["src/a.py::A"]
        graph.file_symbols["src/c.py"] = ["src/c.py::C"]

        payload = graph.get_import_neighborhood("src/a.py")
        self.assertEqual(payload["counts"], {"importers": 1, "imports": 1})
        self.assertEqual(payload["importers"][0]["file"], "src/c.py")
        self.assertEqual(payload["importers"][0]["symbols"], 1)
        self.assertEqual(payload["imports"][0]["file"], "src/b.py")

    def test_absolute_path_is_relativized(self):
        graph = CodeGraph("/repo")
        graph.rev_edges["file:src/a.py"] = {"file:src/b.py"}
        payload = graph.get_import_neighborhood("/repo/src/a.py")
        self.assertEqual(payload["file"], "src/a.py")
        self.assertEqual(payload["counts"]["importers"], 1)


if __name__ == "__main__":
    unittest.main()
