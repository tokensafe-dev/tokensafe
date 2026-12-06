import unittest

from tokensafe.scoped_search import ScopedSearch


class TestCoverageWording(unittest.TestCase):
    def test_index_only_n_of_n_is_not_partial(self):
        markdown = ScopedSearch._render_markdown(
            query="foo",
            matches=[{"file": "a.py", "line": 1, "text": "foo"}],
            total_scanned_files=10,
            timed_out=False,
            max_results=25,
            total_files=10,
            stopped_reason="index_only",
            coverage_complete=False,
            coverage_source="graph_symbol_index",
            root_dir="/tmp/repo",
        )
        self.assertNotIn("Partial scan", markdown)
        self.assertIn("Index-only answer", markdown)
        self.assertIn("index-only: index_only", markdown)

    def test_budget_short_scan_is_partial(self):
        markdown = ScopedSearch._render_markdown(
            query="foo",
            matches=[],
            total_scanned_files=10,
            timed_out=False,
            max_results=25,
            total_files=100,
            stopped_reason="file_budget",
            coverage_complete=False,
            coverage_source="disk_scan",
            root_dir="/tmp/repo",
        )
        self.assertIn("Partial scan", markdown)
        self.assertIn("partial: file_budget", markdown)


if __name__ == "__main__":
    unittest.main()
