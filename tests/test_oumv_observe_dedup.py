"""One read, one graph.

`oumv observe` on a file target must deliver the same skeleton a read would and
seed the read cache, so a later `smart_read_file` answers with a pointer instead
of re-emitting the body. `scoped_search` must reuse the warm GraphEngine instead
of deserializing the index twice per identifier query.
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
from tokensafe.scoped_search import ScopedSearch


def _large_module():
    """~286 lines: above Skeletonizer.MIN_SKELETON_LINES, so a read is a skeleton."""
    lines = []
    for i in range(26):
        lines.append(f"def handler_{i}(x):")
        lines.append(f"    # padding {i}")
        lines.extend(f"    y{i}_{j} = x + {j}" for j in range(8))
        lines.append(f"    return y{i}_7")
    return "\n".join(lines) + "\n"


def _small_module():
    return "\n".join(f"def fn_{i}(x):\n    return x + {i}" for i in range(20)) + "\n"


class ObserveReadDedupTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_dedup_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_dedup_data_")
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
        self.old_epoch = mcp._EPOCH_GEN
        mcp._EPOCH_GEN = 0
        mcp._IN_PROCESS_DELIVERED.clear()
        self.addCleanup(self._restore_globals)

    def _restore_globals(self):
        mcp._EPOCH_GEN = self.old_epoch
        mcp._IN_PROCESS_DELIVERED.clear()

    def _write(self, name, body):
        path = os.path.join(self.ws, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        return path

    def _observe(self, path, level="L1"):
        raw = mcp.handle_tool_call("oumv", {
            "action": "observe",
            "path": path,
            "level": level,
            "workspace_dir": self.ws,
        })
        return json.loads(raw["content"][0]["text"])

    def _read(self, path, **extra):
        args = {"path": path}
        args.update(extra)
        return mcp.handle_tool_call("smart_read_file", args)["content"][0]["text"]

    def test_observe_delivers_the_skeleton_and_a_read_returns_a_pointer(self):
        path = self._write("big.py", _large_module())
        observed = self._observe(path)

        self.assertEqual(observed["targetKind"], "file")
        self.assertIn("skeleton", observed["file"])
        self.assertEqual(observed["file"]["skeletonSource"], "skeleton")

        pointer = self._read(path)
        self.assertIn("Pointer Hit", pointer)
        self.assertLess(len(pointer), 400, "a pointer must not carry the body again")

    def test_l0_observe_stays_a_pulse_and_seeds_nothing(self):
        path = self._write("big.py", _large_module())
        observed = self._observe(path, level="L0")
        self.assertNotIn("skeleton", observed.get("file") or {})
        self.assertEqual(mcp._IN_PROCESS_DELIVERED, {})

    def test_force_full_after_observe_returns_the_file_text_again(self):
        path = self._write("small.py", _small_module())
        self._observe(path)
        self.assertIn("Pointer Hit", self._read(path))

        full = self._read(path, force_full=True)
        self.assertNotIn("Pointer Hit", full)
        self.assertIn("return x + 19", full)

    def test_an_edit_invalidates_the_seeded_entry(self):
        path = self._write("small.py", _small_module())
        self._observe(path)
        self._write("small.py", "def changed():\n    return 42\n")

        text = self._read(path)
        self.assertNotIn("Pointer Hit", text)
        self.assertIn("return 42", text)

    def test_large_file_force_full_returns_text_not_a_pointer(self):
        path = self._write("big.py", _large_module())
        self._observe(path)
        text = self._read(path, force_full=True)
        self.assertNotIn("Pointer Hit", text)
        self.assertIn("handler_25", text)


class ScopedSearchGraphReuseTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_search_reuse_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_search_reuse_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self._drop_instance)
        with open(os.path.join(self.ws, "a.py"), "w", encoding="utf-8") as handle:
            handle.write("def unique_alpha():\n    return 1\n")

    def _drop_instance(self):
        with GraphEngine._instances_lock:
            GraphEngine._instances.pop(os.path.abspath(self.ws), None)

    def test_the_symbol_index_is_the_warm_graph_instance(self):
        graph = GraphEngine.get_instance(self.ws)
        self.assertIs(ScopedSearch._graph_symbol_index(self.ws), graph)

    def test_one_identifier_query_loads_the_graph_once(self):
        GraphEngine.get_instance(self.ws)  # warm
        calls = {"n": 0}
        original = CodeGraph.__init__

        def counted(instance, *args, **kwargs):
            calls["n"] += 1
            return original(instance, *args, **kwargs)

        with patch.object(CodeGraph, "__init__", counted):
            result = ScopedSearch.search("unique_alpha", project_path=self.ws)

        self.assertTrue(result.get("success"))
        self.assertEqual(calls["n"], 0, "a warm index must not be deserialized again")
        self.assertEqual(len(result.get("matches") or []), 1)


if __name__ == "__main__":
    unittest.main()
