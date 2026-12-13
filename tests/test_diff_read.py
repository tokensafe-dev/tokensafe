"""Diff-on-change reads and the post-edit blast-radius hint."""

import os
import tempfile
import unittest
from datetime import datetime
from unittest import mock

from tokensafe import read_baseline
from tokensafe.agent_firewall import AgentFirewall
from tokensafe.graph_engine import CodeGraph, GraphEngine
from tokensafe.mcp_server import handle_tool_call


class TestDiffRead(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = os.path.join(self.tmp.name, "data")
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.data_dir, "metrics.db")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.path = os.path.join(self.tmp.name, "sample.py")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("def hello():\n    return 1\n\n\ndef other():\n    return 2\n")
        self.old_mtime_ns = os.stat(self.path).st_mtime_ns
        self.old_hash = AgentFirewall._file_content_hash(self.path)

    def _stored_path(self) -> str:
        """Baselines are keyed by realpath: on macOS tempfile paths are /var/...
        while the resolved file is /private/var/..., and one file must not get
        two keys (an edit would then look like a missed read)."""
        return os.path.realpath(self.path)

    def _read(self, args):
        result = handle_tool_call("smart_read_file", args)
        return result["content"][0]["text"], result

    def test_first_read_stores_a_raw_baseline(self):
        self._read({"path": self.path})
        base = read_baseline.get("mcp:zcode", self.path)
        if base is None:
            # Session id comes from the MCP runtime; search all stored rows.
            import sqlite3

            with sqlite3.connect(os.environ["TOKENSAFE_DB_PATH"]) as conn:
                row = conn.execute(
                    "SELECT content FROM file_read_baselines WHERE file_path = ?",
                    (self._stored_path(),),
                ).fetchone()
            self.assertIsNotNone(row)
            self.assertIn("def hello", row[0])
        else:
            self.assertIn("def hello", base["content"])

    def test_changed_file_returns_hunks(self):
        self._read({"path": self.path})
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("def hello():\n    return 10\n\n\ndef other():\n    return 2\n")
        text, _ = self._read({"path": self.path, "diff_since": str(self.old_mtime_ns)})
        self.assertIn("// [TS diff since", text)
        self.assertIn("-    return 1", text)
        self.assertIn("+    return 10", text)
        self.assertIn("@@ -1,5 +1,5 @@", text)

    def test_unchanged_by_time_and_hash(self):
        self._read({"path": self.path})
        text, _ = self._read({"path": self.path, "diff_since": str(self.old_mtime_ns)})
        self.assertIn("[TS: unchanged]", text)
        text, _ = self._read({"path": self.path, "diff_since": f"sha256:{self.old_hash}"})
        self.assertIn("[TS: unchanged]", text)

    def test_changed_by_hash_returns_hunks(self):
        self._read({"path": self.path})
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("def hello():\n    return 7\n\n\ndef other():\n    return 2\n")
        text, _ = self._read({"path": self.path, "diff_since": f"sha256:{self.old_hash}"})
        self.assertIn("// [TS diff since", text)
        self.assertIn("+    return 7", text)

    def test_a_rewrite_falls_back_to_a_full_read(self):
        self._read({"path": self.path})
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(f"x{i} = {i}" for i in range(200)) + "\n")
        text, _ = self._read({"path": self.path, "diff_since": str(self.old_mtime_ns)})
        self.assertNotIn("// [TS diff since", text)
        self.assertIn("x199", text)

    def test_stub_does_not_overwrite_the_baseline(self):
        self._read({"path": self.path})
        self._read({"path": self.path, "diff_since": str(self.old_mtime_ns)})
        # The unchanged stub must not become the stored baseline.
        import sqlite3

        with sqlite3.connect(os.environ["TOKENSAFE_DB_PATH"]) as conn:
            row = conn.execute(
                "SELECT content FROM file_read_baselines WHERE file_path = ?",
                (self._stored_path(),),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("def hello", row[0])
        self.assertNotIn("[TS: unchanged]", row[0])


class _FakeGraph:
    def get_file_impact_summary(self, rel_path, limit=5):
        return {
            "file": rel_path,
            "importers": ["caller.py"],
            "callers": ["caller.py::run"],
            "endpoints": 0,
            "counts": {"importers": 1, "callers": 1},
            "provenance": "static",
        }


class _VanishingGraph(_FakeGraph):
    def __init__(self):
        self.snapshots = 0

    def symbol_names(self, rel_path):
        self.snapshots += 1
        return {"run"} if self.snapshots == 1 else set()

    def unreferenced_symbols(self, rel_path, before):
        return ["run"] if "run" in (before or set()) else []


class TestBlastRadiusHint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = os.path.join(self.tmp.name, "data")
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.data_dir, "metrics.db")
        os.environ["TOKENSAFE_VERIFY_DEFAULT"] = "off"
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_VERIFY_DEFAULT", None)
        self.path = os.path.join(self.tmp.name, "app.py")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("def run():\n    return 1\n")

    def _edit(self):
        return {
            "cwd": self.tmp.name,
            "path": "app.py",
            "edits": [{
                "hunks": [{
                    "target": "    return 1\n",
                    "replacement": ["    return 2", ""],
                }],
            }],
            "verify": "off",
        }

    def test_impact_line_is_appended_for_a_warm_graph(self):
        with mock.patch.object(GraphEngine, "get_cached", return_value=_FakeGraph()), \
             mock.patch.object(AgentFirewall, "was_delivered", return_value=False):
            result = handle_tool_call("apply_edits", self._edit())
        text = result["content"][0]["text"]
        self.assertIn("Applied 1 file(s)", text)
        self.assertIn("oumv impact (static): 1 importer(s), 1 static caller(s)", text)
        self.assertIn("oumv(action='understand'", text)
        self.assertNotIn("repo_map(view='importers'", text)

    def test_a_removed_symbol_with_no_callers_is_named(self):
        # The importer/caller count cannot see that the edited symbol itself
        # is gone; the pre-edit snapshot can.
        with mock.patch.object(GraphEngine, "get_cached", return_value=_VanishingGraph()), \
             mock.patch.object(AgentFirewall, "was_delivered", return_value=False):
            result = handle_tool_call("apply_edits", self._edit())
        text = result["content"][0]["text"]
        self.assertIn("removed run: 0 references left (dead code candidate)", text)

    def test_no_graph_means_no_impact_line(self):
        with mock.patch.object(GraphEngine, "get_cached", return_value=None):
            result = handle_tool_call("apply_edits", self._edit())
        text = result["content"][0]["text"]
        self.assertNotIn("impact (static)", text)


class TestFileImpactSummary(unittest.TestCase):
    def test_importers_and_callers_are_counted(self):
        graph = CodeGraph(tempfile.gettempdir())
        graph.rev_edges["file:src/a.py"] = {"file:src/b.py"}
        graph.file_symbols["src/a.py"] = ["src/a.py::run"]
        graph.rev_edges["call:run"] = {"src/b.py::main"}
        summary = graph.get_file_impact_summary("src/a.py")
        self.assertEqual(summary["counts"], {"importers": 1, "callers": 1})
        self.assertEqual(summary["importers"], ["src/b.py"])
        self.assertEqual(summary["callers"], ["src/b.py"])


if __name__ == "__main__":
    unittest.main()
