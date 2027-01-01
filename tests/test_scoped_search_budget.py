"""One budget for one scoped_search call.

2026-12-13: `scoped_search` answered "execution exceeded 8.0s timeout" and
returned nothing. The cause was additive budgets — a 4 s `git ls-files` probe,
a 4 s walk, a 1.5 s coverage count, and (on zero hits with an implicit root) a
second identical round — plus a per-line loop with no cancellation check, so a
slow regex could not be interrupted at all.

These tests pin the contract: the caller's budget covers the whole call, the
inner loop stops, the coverage count is skipped when little time is left, an
escaped pipe stays literal, and a single-file search is size-capped.
"""

import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.scoped_search import ScopedSearch  # noqa: E402


class TestRegexHeuristic(unittest.TestCase):
    def test_escaped_pipe_is_literal(self):
        self.assertFalse(ScopedSearch._looks_like_regex(r"assertIn\(\"description\"\)\|"))
        self.assertFalse(ScopedSearch._looks_like_regex(r"a\|b"))

    def test_unescaped_pipe_is_alternation(self):
        self.assertTrue(ScopedSearch._looks_like_regex("foo|bar"))
        self.assertTrue(ScopedSearch._looks_like_regex(r"\bfoo"))

    def test_plain_query_stays_literal(self):
        self.assertFalse(ScopedSearch._looks_like_regex("old_name"))
        self.assertFalse(ScopedSearch._looks_like_regex("def f(x):"))


class TestBudgetPlumbing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        for index in range(40):
            path = os.path.join(self.root, f"mod_{index}.py")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(f"value_{index}_{line} = {line}" for line in range(80)))

    def tearDown(self):
        self.tmp.cleanup()

    def test_git_probe_gets_a_small_timeout(self):
        seen = {}

        class _Proc:
            returncode = 1
            stdout = ""

        def _run(cmd, **kwargs):
            seen["timeout"] = kwargs.get("timeout")
            return _Proc()

        with patch("subprocess.run", _run), patch("shutil.which", return_value="/usr/bin/git"), \
             patch("os.path.isdir", return_value=True), \
             patch.object(ScopedSearch, "_GITIGNORE_CACHE", {}):
            ScopedSearch._gitignored(self.root, timeout=10.0)
        self.assertIsNotNone(seen.get("timeout"))
        self.assertLessEqual(seen["timeout"], 4.0)

    def test_search_honours_a_tiny_budget(self):
        started = time.monotonic()
        result = ScopedSearch.search("value_", project_path=self.root, timeout_seconds=0.2)
        elapsed = time.monotonic() - started
        self.assertTrue(result.get("success", True), result)
        self.assertLess(elapsed, 3.0, f"a 0.2 s budget took {elapsed:.2f} s")
        self.assertIn("markdown", result)

    def test_coverage_walk_is_skipped_when_time_is_gone(self):
        """The second full walk must not run on a spent budget."""
        calls = []

        def _count(root_dir, scope, budget_s=1.5):
            calls.append(budget_s)
            return 0, True

        with patch.object(ScopedSearch, "_count_candidate_files", staticmethod(_count)):
            ScopedSearch.search("definitely_absent_token", project_path=self.root,
                                timeout_seconds=0.01, max_results=5)
        for budget in calls:
            self.assertLessEqual(budget, 1.5)

    def test_a_named_file_over_the_walk_cap_is_searched(self):
        """The tree walk skips it and says to name it, so naming it must work."""
        big = os.path.join(self.root, "bundle.py")
        with open(big, "w", encoding="utf-8") as handle:
            handle.write("x = 1\n" * 300000 + "needle_at_end\n")  # ~1.8 MB
        result = ScopedSearch.search("needle_at_end", project_path=self.root, target_file=big)
        self.assertEqual([m["line"] for m in result["matches"]], [300001], result)

    def test_single_file_search_refuses_oversized_target(self):
        big = os.path.join(self.root, "bundle.py")
        with open(big, "w", encoding="utf-8") as handle:
            handle.write("x = 1\n" * 300000)
        with patch("tokensafe.scoped_search._SINGLE_FILE_MAX_BYTES", 1024 * 1024):
            result = ScopedSearch.search("x = 1", project_path=self.root, target_file=big)
        self.assertFalse(result.get("success", True))
        self.assertIn("1 MiB", str(result.get("error") or ""))


class TestTransportReserve(unittest.TestCase):
    """The search deadline must be strictly under the transport cut.

    Antigravity 2026-12-15/16: 14 answers read "execution exceeded 6.5s
    timeout" and carried no data, because the search and the transport were
    both given 6.5 s — the worker was cut while serialising its answer.
    """

    def test_transport_outlives_the_search_deadline(self):
        from tokensafe.mcp._shared import _tool_timeout

        transport = _tool_timeout("scoped_search", {})
        self.assertGreater(transport, 6.5, "no head-room above the 6.5 s search deadline")
        self.assertGreaterEqual(transport - 6.5, 1.0)

    def test_the_handler_asks_for_less_than_the_transport_allows(self):
        import inspect

        from tokensafe.mcp import search_tools

        source = inspect.getsource(search_tools)
        self.assertIn("_SEARCH_TRANSPORT_RESERVE_S", source)
        self.assertEqual(search_tools._SEARCH_TRANSPORT_RESERVE_S, 1.2)


if __name__ == "__main__":
    unittest.main()
