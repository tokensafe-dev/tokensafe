"""A literal (text-mode) query written in regex syntax must not answer a silent
'0 matches': it is retried once as regex and labelled, or the zero is explained."""
try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import os
import shutil
import tempfile
import unittest

FILES = {
    "src/alpha.py": "def alpha_handler():\n    return 1\n",
    "src/beta.py": "def beta_handler():\n    return 2\n",
    "src/pipes.py": "x = a || b\n",
}


class TestRegexRetry(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_regex_retry_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for rel, body in FILES.items():
            path = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)

    # --- detection -------------------------------------------------------
    def test_detection(self):
        from tokensafe.scoped_search import ScopedSearch
        for q in ("A|B|C", r"\bfoo", "foo.*bar", r"call\(x", r"a\.b"):
            self.assertTrue(ScopedSearch.looks_like_intended_regex(q), q)
        for q in ("plain text", "a.b", r"a\|b", "foo(", "(unclosed|x"):
            self.assertFalse(ScopedSearch.looks_like_intended_regex(q), q)

    # --- single query path -------------------------------------------------
    def test_single_auto_mode_dot_star_is_retried_as_regex(self):
        from tokensafe.scoped_search import ScopedSearch
        # '.*' is not auto-detected as regex up front; the zero literal pass
        # triggers one labelled regex retry.
        res = ScopedSearch.search("alpha_.*handler", project_path=self.root)
        self.assertTrue(res.get("retried_as_regex"))
        self.assertEqual({m["file"] for m in res["matches"]}, {"src/alpha.py"})
        self.assertIn("auto-retried as regex", res["markdown"])

    def test_single_file_target_is_retried(self):
        from tokensafe.scoped_search import ScopedSearch
        target = os.path.join(self.root, "src", "alpha.py")
        res = ScopedSearch.search(r"def alpha.*\(", project_path=self.root, target_file=target)
        self.assertTrue(res.get("retried_as_regex"))
        self.assertEqual(res["total_matches"], 1)

    def test_single_explicit_literal_zero_gets_hint_not_retry(self):
        from tokensafe.scoped_search import ScopedSearch
        res = ScopedSearch.search("alpha_handler|beta_handler", project_path=self.root, use_regex=False)
        self.assertFalse(res.get("retried_as_regex"))
        self.assertEqual(res["total_matches"], 0)
        self.assertIn("pass use_regex=true", res["markdown"])

    def test_single_genuine_literal_pipe_is_not_reinterpreted(self):
        from tokensafe.scoped_search import ScopedSearch
        res = ScopedSearch.search("a || b", project_path=self.root, use_regex=False)
        self.assertFalse(res.get("retried_as_regex"))
        self.assertEqual(res["total_matches"], 1)
        self.assertNotIn("use_regex=true", res["markdown"])

    def test_single_zero_both_ways_is_explained(self):
        from tokensafe.scoped_search import ScopedSearch
        res = ScopedSearch.search("nope_zz.*nada_qq", project_path=self.root)
        self.assertEqual(res["total_matches"], 0)
        self.assertIn("as literal and as regex", res["markdown"])

    # --- batch path ------------------------------------------------------
    def test_batch_text_alternation_is_treated_as_regex_up_front(self):
        from tokensafe.batch_search import execute_batch_search
        out = execute_batch_search(
            [{"pattern": "alpha_handler|beta_handler", "path": "src"}], cwd=self.root
        )
        res = out["results"][0]
        self.assertEqual(res["count"], 2)
        self.assertFalse(res.get("retried_as_regex"))
        self.assertNotIn("regex_note", res)
        self.assertNotIn("auto-retried as regex", out["summary_md"])

    def test_batch_genuine_literal_pipe_is_not_reinterpreted(self):
        from tokensafe.batch_search import _execute_single_query
        res = _execute_single_query({"type": "text", "pattern": "a || b"}, self.root)
        self.assertEqual(res["count"], 1)
        self.assertNotIn("regex_note", res)

    def test_batch_zero_regex_is_reported_as_regex(self):
        from tokensafe.batch_search import execute_batch_search
        out = execute_batch_search([{"pattern": "nope_zz|nada_qq"}], cwd=self.root)
        self.assertEqual(out["results"][0]["count"], 0)
        self.assertFalse(out["results"][0].get("retried_as_regex"))
        self.assertIn("[regex]", out["summary_md"])
        self.assertNotIn("as literal and as regex", out["summary_md"])

    def test_batch_literal_pipe_occurrence_still_runs_regex(self):
        from tokensafe.batch_search import execute_batch_search
        path = os.path.join(self.root, "src", "literal.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("x = alpha_handler|beta_handler\n")
        out = execute_batch_search(
            [{"pattern": "alpha_handler|beta_handler"}], cwd=self.root
        )
        res = out["results"][0]
        files = {m["file"] for m in res["matches"]}
        self.assertIn("src/literal.py", files)
        self.assertIn("src/alpha.py", files)
        self.assertIn("src/beta.py", files)
        self.assertFalse(res.get("retried_as_regex"))

    def test_batch_explicit_regex_type_unchanged(self):
        from tokensafe.batch_search import _execute_single_query
        res = _execute_single_query({"type": "regex", "pattern": "alpha_handler|beta_handler"}, self.root)
        self.assertEqual(res["count"], 2)
        self.assertNotIn("regex_note", res)

    def test_batch_plain_literal_zero_has_no_regex_note(self):
        from tokensafe.batch_search import _execute_single_query
        res = _execute_single_query({"type": "text", "pattern": "does_not_exist_anywhere"}, self.root)
        self.assertEqual(res["count"], 0)
        self.assertNotIn("regex_note", res)


if __name__ == "__main__":
    unittest.main()
