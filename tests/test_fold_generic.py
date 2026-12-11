"""Generic folding of unrecognised output: noise runs collapse, errors never do.

These are the cases a per-runner parser cannot cover — an unknown CI, a plugin's
own log format, a shell script. The rules are the ones fastsh proved out: fold a
run of build/compile progress into one counted line, fold a run of passing tests,
fold exact duplicates, and leave every error and warning where it was.
"""

import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.output_fold import fold_lines, fold_runs, is_error_line


class TestFoldRuns(unittest.TestCase):
    def test_build_progress_run_collapses_to_one_counted_line(self):
        lines = ["Compiling alpha v1.0", "Compiling beta v1.1"] + [
            f"Compiling crate_{index} v0.{index}" for index in range(30)
        ] + ["Finished release"]
        folded = fold_runs(lines)
        self.assertIn("[folded 32 build progress lines]", folded)
        self.assertIn("Finished release", folded)
        self.assertLess(len(folded), 6)

    def test_passing_test_run_collapses_but_short_runs_survive(self):
        passing = [f"ok tests/test_{index}.py" for index in range(12)]
        folded = fold_runs(passing)
        self.assertEqual(folded, ["[folded 12 passing test lines]"])
        short = ["ok tests/test_a.py", "ok tests/test_b.py"]
        self.assertEqual(fold_runs(short), short)

    def test_duplicates_collapse_with_a_count(self):
        folded = fold_runs(["same line"] * 6 + ["done"])
        self.assertEqual(folded, ["same line", "... [repeated 5 more times]", "done"])

    def test_error_and_warning_lines_are_never_folded_away(self):
        lines = [f"Compiling crate_{index}" for index in range(20)]
        lines.insert(7, "error[E0308]: mismatched types")
        lines.insert(8, "warning: unused variable")
        folded = fold_runs(lines)
        self.assertIn("error[E0308]: mismatched types", folded)
        self.assertIn("warning: unused variable", folded)
        self.assertTrue(any("build progress" in line for line in folded))

    def test_a_line_that_merely_mentions_error_is_kept(self):
        lines = ["error: first"] + ["ok test"] * 10
        folded = fold_runs(lines)
        self.assertEqual(folded[0], "error: first")


class TestFoldLines(unittest.TestCase):
    def test_every_error_survives_the_budget(self):
        lines = [f"line {index}" for index in range(200)]
        errors = [f"error: failure {index}" for index in range(100)]
        lines[100:100] = errors
        folded = fold_lines(lines)
        kept_errors = [line for line in folded if line.startswith("error: failure")]
        self.assertEqual(len(kept_errors), 100)

    def test_noise_is_dropped_with_markers(self):
        lines = [f"noise {index}" for index in range(300)]
        folded = fold_lines(lines)
        self.assertLess(len(folded), 60)
        self.assertTrue(any("omitted by TokenSafe" in line for line in folded))

    def test_short_output_is_untouched(self):
        lines = ["a", "b", "c"]
        self.assertEqual(fold_lines(lines), lines)

    def test_error_overflow_is_stated(self):
        lines = [f"error: failure {index}" for index in range(500)]
        folded = fold_lines(lines)
        self.assertTrue(any("more error lines" in line for line in folded))

    def test_is_error_line_covers_common_failures(self):
        for line in ("error: cannot find module 'x'", "Traceback (most recent call last):",
                     "FAILED tests/test_a.py", "panic: runtime error", "✖ build failed"):
            self.assertTrue(is_error_line(line), line)
        self.assertFalse(is_error_line("Compiling alpha v1.0"))


if __name__ == "__main__":
    unittest.main()
