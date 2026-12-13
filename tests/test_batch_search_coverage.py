"""Batch coverage lines say the same things the single-query tool says.

The two answers are read side by side, so the vocabulary has to match: a batch
that printed only `_capped` left the caller unable to tell a complete scan from
one that stopped after 37 of 1,920 files.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.batch_search import _coverage_note, execute_batch_search


class CoverageNoteTest(unittest.TestCase):
    def test_complete_with_known_total_reports_the_ratio(self):
        note = _coverage_note({"type": "glob", "scanned_files": 12, "total_files": 12})
        self.assertEqual(note, "_coverage: scanned 12/12 files, complete._")

    def test_complete_without_a_total_says_total_unknown(self):
        # A streaming search that stopped at the result cap never enumerated the
        # tree, and inventing a denominator would be worse than admitting that.
        note = _coverage_note({"type": "text", "source": "python", "scanned_files": 37})
        self.assertIn("scanned 37 files, total unknown", note)

    def test_capped_keeps_the_cap_warning_and_adds_coverage(self):
        note = _coverage_note({"type": "text", "source": "python", "scanned_files": 37, "truncated": True})
        self.assertIn("_capped:", note)
        self.assertIn("scanned 37 files", note)
        self.assertIn("raise `max_results`", note)

    def test_partial_names_the_budget_that_stopped_it(self):
        note = _coverage_note({
            "type": "text", "source": "python", "scanned_files": 5,
            "partial": True, "stopped_reason": "file_budget",
        })
        self.assertIn("partial", note)
        self.assertIn("file cap", note)
        self.assertIn("narrow `path`", note)

    def test_source_is_named_when_it_is_not_a_disk_scan(self):
        note = _coverage_note({
            "type": "symbol", "source": "graph_symbol_index",
            "scanned_files": 3, "total_files": 3,
        })
        self.assertIn("source: graph_symbol_index", note)

    def test_git_has_no_coverage_to_report(self):
        self.assertIsNone(_coverage_note({"type": "git", "matches": []}))

    def test_nothing_known_prints_nothing(self):
        self.assertIsNone(_coverage_note({"type": "text", "matches": []}))


class BatchReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_batch_cov_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for name in ("alpha.ts", "beta.ts", "gamma.ts"):
            with open(os.path.join(self.tmp, name), "w", encoding="utf-8") as handle:
                handle.write("export const value = 1\n")

    def test_glob_query_reports_a_complete_ratio(self):
        report = execute_batch_search(
            [{"query": "*.ts", "type": "glob", "path": self.tmp}], cwd=self.tmp
        )
        self.assertTrue(report["success"])
        self.assertIn("_coverage: scanned 3/3 files, complete", report["summary_md"])

    def test_text_query_reports_scanned_files_on_the_python_path(self):
        from tokensafe import batch_search

        # ripgrep reports hits, not how much of the tree it read: when it answers,
        # there is nothing to claim, and the note stays silent rather than
        # inventing a number. The python fallback does count, so it reports.
        with patch.object(batch_search, "_run_rg_query", return_value=None):
            report = execute_batch_search(
                [{"query": "export const", "type": "text", "path": self.tmp}], cwd=self.tmp
            )
        self.assertIn("_coverage: scanned", report["summary_md"])
        self.assertIn("total unknown", report["summary_md"])

    def test_ripgrep_answer_claims_no_number_it_does_not_have(self):
        from tokensafe import batch_search

        # Pinned to the ripgrep branch instead of hoping ripgrep is installed:
        # on a machine without it the python fallback answers, counts files and
        # prints a number, which is the behaviour of the test above, not this one.
        rg_answer = (
            [
                {"file": "alpha.ts", "line": 1, "text": "export const value = 1"},
                {"file": "beta.ts", "line": 1, "text": "export const value = 1"},
                {"file": "gamma.ts", "line": 1, "text": "export const value = 1"},
            ],
            {"stopped_reason": "complete"},
        )
        with patch.object(batch_search, "_run_rg_query", return_value=rg_answer):
            report = execute_batch_search(
                [{"query": "export const", "type": "text", "path": self.tmp}], cwd=self.tmp
            )
        self.assertNotIn("_coverage: scanned", report["summary_md"])

    def test_a_capped_query_never_looks_complete(self):
        report = execute_batch_search(
            [{"query": "export const", "type": "text", "path": self.tmp, "max_results": 1}],
            cwd=self.tmp,
        )
        self.assertIn("_capped:", report["summary_md"])
        self.assertNotIn("complete._", report["summary_md"])


if __name__ == "__main__":
    unittest.main()
