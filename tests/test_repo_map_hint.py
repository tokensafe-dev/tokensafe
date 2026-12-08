"""repo_map God Nodes hint and OUMV advisory telemetry."""

import os
import shutil
import tempfile
import unittest

from tokensafe.mcp_server import handle_tool_call
from tokensafe.metrics import MetricsTracker


class _TempEnv(unittest.TestCase):
    def setUp(self):
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_adoption_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        data_dir = os.path.join(self.tmp, "_data")
        os.makedirs(data_dir, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data_dir, "metrics.db")
        with open(os.path.join(self.tmp, "a.py"), "w", encoding="utf-8") as handle:
            handle.write("def a():\n    return 1\n")
        # These are process-wide adoption markers; a shuffled run must not
        # inherit a hint already spent by another module.
        from tokensafe import mcp_server as _mcp
        _mcp._REPO_MAP_PENDING.clear()
        _mcp._REPO_MAP_GRAPH_SEEN.clear()
        _mcp._REPO_MAP_HINTED.clear()

    def tearDown(self):
        if self._orig_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._orig_data_dir
        if self._orig_db_path is None:
            os.environ.pop("TOKENSAFE_DB_PATH", None)
        else:
            os.environ["TOKENSAFE_DB_PATH"] = self._orig_db_path


class RepoMapHintTest(_TempEnv):
    def _tree(self):
        res = handle_tool_call("repo_map", {"view": "tree", "path": self.tmp})
        return res["content"][0]["text"]

    def test_first_tree_gets_the_god_nodes_hint(self):
        self.assertIn("God Nodes", self._tree())

    def test_second_tree_does_not_repeat_the_hint(self):
        self._tree()
        self.assertNotIn("God Nodes", self._tree())

    def test_tree_after_graph_has_no_hint(self):
        handle_tool_call("repo_map", {"view": "graph", "project_path": self.tmp})
        self.assertNotIn("God Nodes", self._tree())


class OumvAdvisoryTelemetryTest(_TempEnv):
    def test_advisory_events_are_counted(self):
        tracker = MetricsTracker()
        tracker.record_event("mcp:zcode", "OUMV_NUDGE", 0, 0,
                             details={"file": "a.py", "workspace": "repo"})
        adoption = tracker.get_oumv_adoption()
        self.assertGreaterEqual(adoption["oumv_advisory_shown"], 1)
        self.assertGreaterEqual(adoption["oumv_advisory_sessions"], 1)


if __name__ == "__main__":
    unittest.main()
