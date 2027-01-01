"""Regression tests for the scoped_search coverage contract and brace globs."""
try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import os
import shutil
import tempfile
import unittest

FILES = {
    "tabs/VipTab.tsx": "export const VipTab = 1;\n",
    "tabs/AdsTab.tsx": "export const AdsTab = 1;\n// AdsTab helper\n",
    "tabs/AmbassadorsTab.tsx": "export const AmbassadorsTab = 1;\n",
    "tabs/ContestsTab.tsx": "export const ContestsTab = 1;\n",
    "other/foo.py": "def foo():\n    return 1\n",
}


class TestScopedSearchContract(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_search_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for rel, body in FILES.items():
            path = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)

    def test_path_to_a_file_searches_only_that_file(self):
        from tokensafe.scoped_search import ScopedSearch
        target = os.path.join(self.root, "tabs", "AdsTab.tsx")
        res = ScopedSearch.search("AdsTab", project_path=self.root, target_file=target)
        self.assertTrue(res["path_is_file"])
        self.assertEqual(res["source"], "file_scan")
        self.assertEqual({m["file"] for m in res["matches"]}, {"tabs/AdsTab.tsx"})
        self.assertEqual(res["scanned_files"], 1)
        self.assertEqual(res["total_files"], 1)
        self.assertTrue(all("AmbassadorsTab" not in m["text"] for m in res["matches"]))

    def test_result_cap_reports_truncation_and_real_totals(self):
        from tokensafe.scoped_search import ScopedSearch
        res = ScopedSearch.search("Tab", project_path=self.root, max_results=1)
        self.assertTrue(res["truncated"])
        self.assertEqual(res["coverage"]["stopped_reason"], "max_results")
        self.assertLessEqual(res["scanned_files"], res["total_files"])
        self.assertEqual(res["total_files"], 5)
        self.assertIn("stopped at the result cap", res["markdown"])
        self.assertIn("not scanned", res["markdown"])

    def test_every_disk_answer_carries_coverage(self):
        from tokensafe.scoped_search import ScopedSearch
        res = ScopedSearch.search("ContestsTab", project_path=self.root)
        self.assertIn("scanned_files", res)
        self.assertIn("total_files", res)
        self.assertIn("partial", res)
        self.assertIn("coverage", res)
        self.assertIn("_coverage:", res["markdown"])

    def test_glob_brace_patterns_are_expanded(self):
        from tokensafe.batch_search import _run_glob_search
        hits, scanned, total = _run_glob_search("**/*{Vip,Ads}*.tsx", self.root)
        self.assertEqual(set(hits), {"tabs/AdsTab.tsx", "tabs/VipTab.tsx"})
        self.assertEqual(scanned, total)
        self.assertEqual(total, 5)

    def test_glob_zero_match_is_explained_not_silent(self):
        from tokensafe.batch_search import _execute_single_query
        res = _execute_single_query({"type": "glob", "pattern": "**/*{Zzz}*.tsx"}, self.root)
        self.assertEqual(res["count"], 0)
        self.assertIn("note", res)
        self.assertEqual(res["total_files"], 5)

    def test_invalid_glob_is_an_error(self):
        from tokensafe.batch_search import _execute_single_query
        res = _execute_single_query({"type": "glob", "pattern": "**/*{Vip,Ads.tsx"}, self.root)
        self.assertEqual(res["count"], 0)
        self.assertIn("invalid glob pattern", res["error"])


class TestDotDirectories(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_search_dots_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for rel, body in {
            ".github/workflows/deploy.yml": "name: deploy\n",
            ".env": "BOT_TOKEN=secret\n",
            ".env.example": "BOT_TOKEN=\n",
            "src/app.py": "print('ok')\n",
        }.items():
            path = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(body)

    def test_glob_finds_github_workflows(self):
        from tokensafe.batch_search import _run_glob_search
        hits, _scanned, _total = _run_glob_search("*deploy*", self.root)
        self.assertIn(".github/workflows/deploy.yml", hits)

    def test_glob_does_not_scan_dot_env(self):
        from tokensafe.batch_search import _run_glob_search
        hits, _scanned, _total = _run_glob_search(".env", self.root)
        self.assertEqual(hits, [])
        example, _scanned, _total = _run_glob_search(".env.example", self.root)
        self.assertEqual(example, [".env.example"])


if __name__ == "__main__":
    unittest.main()
