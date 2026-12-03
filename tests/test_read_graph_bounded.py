import os
import tempfile
import unittest
from unittest import mock

from tokensafe.graph_engine import GraphEngine
from tokensafe.mcp_server import _graph_for_read


class ReadGraphBoundedTest(unittest.TestCase):
    """A read must not cold-crawl a vendor/monorepo root (host deadline 30 s)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_read_graph_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        with open(os.path.join(self.tmp, "go.mod"), "w", encoding="utf-8") as handle:
            handle.write("module example.com/app\n\ngo 1.22\n")
        self.target = os.path.join(self.tmp, "svc.go")
        with open(self.target, "w", encoding="utf-8") as handle:
            handle.write("package app\n\nfunc CreateSeat() {}\n")

    def test_cold_read_uses_a_one_file_graph_and_never_crawls(self):
        root = os.path.abspath(self.tmp)
        with mock.patch.object(GraphEngine, "_instances", {}), \
             mock.patch.object(GraphEngine, "get_instance", side_effect=AssertionError("cold project crawl")), \
             mock.patch.object(GraphEngine, "is_warm", return_value=False), \
             mock.patch.object(GraphEngine, "_crawl_is_bounded", return_value=False):
            graph, rel = _graph_for_read(self.target)
        self.assertEqual(rel, "svc.go")
        self.assertTrue(graph.file_symbols)
        self.assertEqual(set(graph.file_symbols), {"svc.go"})

    def test_warm_project_graph_is_reused(self):
        graph, rel = _graph_for_read(self.target)
        with mock.patch.object(GraphEngine, "is_warm", return_value=True), \
             mock.patch.object(GraphEngine, "for_file", return_value=(graph, rel)) as project:
            selected, selected_rel = _graph_for_read(self.target)
        project.assert_called_once_with(self.target)
        self.assertIs(selected, graph)
        self.assertEqual(selected_rel, rel)


    def test_small_project_keeps_cross_file_symbols(self):
        graph, rel = _graph_for_read(self.target)
        with mock.patch.object(GraphEngine, "is_warm", return_value=False), \
             mock.patch.object(GraphEngine, "_crawl_is_bounded", return_value=True), \
             mock.patch.object(GraphEngine, "for_file", return_value=(graph, rel)) as project:
            selected, selected_rel = _graph_for_read(self.target)
        project.assert_called_once_with(self.target)
        self.assertIs(selected, graph)


if __name__ == "__main__":
    unittest.main()
