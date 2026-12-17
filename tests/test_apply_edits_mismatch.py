"""apply_edits after a target misses (v5.8.0): a diff with exits instead of the whole
block, target-less range hunks and the explicit match_whitespace opt-in.

The 2026-12-04 Antigravity transcripts showed the old advice ("Retry with
start_line=…, end_line=…") could never succeed when the target text itself was
wrong — a range only scopes the search — and the same call was sent three times.
"""
import os
import shutil
import tempfile
import unittest

from tokensafe.batch_editor import _apply_hunk_to_text, execute_batch_edits


def _css_file(tmp):
    """A 52-line file whose 49-rule block has one blank line in the middle."""
    path = os.path.join(tmp, "index.css")
    rules = [f".rule-{i} {{ color: red; }}" for i in range(49)]
    lines = [".a { x: 1; }"] + rules[:20] + [""] + rules[20:] + [".z { y: 2; }"]
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return "index.css", "\n".join(rules)


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_mismatch_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _text(self, rel):
        with open(os.path.join(self.tmp, rel), encoding="utf-8") as handle:
            return handle.read()

    def _run(self, hunk):
        return execute_batch_edits([{"path": "index.css", "hunks": [hunk]}], cwd=self.tmp)


class TestMismatchDiagnosis(_TmpCase):
    def test_miss_names_the_block_the_kind_and_the_exits_without_echoing_it(self):
        _rel, target = _css_file(self.tmp)
        result = self._run({"target": target, "replacement": ["REPL"]})
        self.assertFalse(result["success"])
        error = result["failed_files"][0]["error"]
        self.assertIn("closest block is lines 2-51 (whitespace_only, 1 line(s) differ)", error)
        # Exits: the range hunk, the whitespace opt-in, the diff.
        self.assertIn("without 'target', start_line=2, end_line=51", error)
        self.assertIn("match_whitespace: true", error)
        self.assertIn("Diff (target -> file):", error)
        self.assertIn("+<blank line>", error)
        # Only the differing line is echoed, never the block.
        self.assertNotIn(".rule-10", error)
        self.assertNotIn("similarity 100%", error)

    def test_content_difference_offers_no_whitespace_exit(self):
        _rel, target = _css_file(self.tmp)
        result = self._run({"target": target.replace(".rule-7", ".rule-seven"), "replacement": ["REPL"]})
        error = result["failed_files"][0]["error"]
        self.assertIn("content_differs, 3 line(s) differ", error)
        self.assertIn("-.rule-seven { color: red; }", error)
        self.assertIn("+.rule-7 { color: red; }", error)
        self.assertNotIn("match_whitespace", error)

    def test_top_level_error_carries_the_per_file_reason(self):
        # A model reading only `error` saw just "validation failed" and retried
        # the same hunk blind; the reason must be in the top-level text too.
        _rel, target = _css_file(self.tmp)
        result = self._run({"target": target.replace(".rule-7", ".rule-seven"), "replacement": ["REPL"]})
        top = result["error"]
        self.assertIn("Batch edit validation failed on 1 file(s).", top)
        self.assertIn("index.css:", top)
        self.assertIn("closest block is lines", top)

    def test_diff_is_capped_at_twenty_lines(self):
        path = os.path.join(self.tmp, "index.css")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(f".old-{i} {{}}" for i in range(60)) + "\n")
        result = self._run({"target": "\n".join(f".new-{i} {{}}" for i in range(60)), "replacement": ["x"]})
        error = result["failed_files"][0]["error"]
        self.assertIn("... 100 more differing line(s)", error)
        self.assertLess(len(error), 1500)


class TestTargetLessRangeHunk(_TmpCase):
    def test_replaces_exactly_the_named_lines_and_reports_them(self):
        _rel, _target = _css_file(self.tmp)
        result = self._run({"start_line": 2, "end_line": 51, "replacement": ["REPL"]})
        self.assertTrue(result["success"], result)
        # A replacement without a trailing newline still lands on its own line.
        self.assertEqual(self._text("index.css").split("\n")[:3], [".a { x: 1; }", "REPL", ".z { y: 2; }"])
        shift = result["applied_files"][0]["line_shifts"][0]
        self.assertEqual((shift["start"], shift["end"], shift["lines"]), (2, 51, 1))

    def test_needs_both_bounds(self):
        _rel, _target = _css_file(self.tmp)
        for hunk in ({"replacement": ["REPL"]}, {"start_line": 2, "replacement": ["REPL"]}):
            result = self._run(hunk)
            self.assertFalse(result["success"])
            self.assertIn("either 'target' or both 'start_line' and 'end_line'", result["failed_files"][0]["error"])

    def test_empty_replacement_deletes_the_lines(self):
        path = os.path.join(self.tmp, "index.css")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("one\ntwo\nthree\n")
        result = self._run({"start_line": 2, "end_line": 2, "replacement": [""]})
        self.assertTrue(result["success"], result)
        self.assertEqual(self._text("index.css"), "one\nthree\n")

    def test_last_line_keeps_the_absent_trailing_newline(self):
        path = os.path.join(self.tmp, "index.css")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("one\ntwo\nthree")
        result = self._run({"start_line": 3, "end_line": 3, "replacement": ["THREE"]})
        self.assertTrue(result["success"], result)
        self.assertEqual(self._text("index.css"), "one\ntwo\nTHREE")

    def test_crlf_file_keeps_its_line_endings(self):
        path = os.path.join(self.tmp, "index.css")
        with open(path, "wb") as handle:
            handle.write(b"one\r\ntwo\r\nthree\r\n")
        result = self._run({"start_line": 2, "end_line": 2, "replacement": ["TWO"]})
        self.assertTrue(result["success"], result)
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"one\r\nTWO\r\nthree\r\n")


class TestMatchWhitespace(_TmpCase):
    def test_applies_at_the_unique_block_that_differs_in_whitespace_only(self):
        _rel, target = _css_file(self.tmp)
        result = self._run({"target": target, "replacement": ["REPL"], "match_whitespace": True})
        self.assertTrue(result["success"], result)
        self.assertEqual(self._text("index.css").split("\n")[:3], [".a { x: 1; }", "REPL", ".z { y: 2; }"])

    def test_never_applies_when_content_differs(self):
        _rel, target = _css_file(self.tmp)
        result = self._run({
            "target": target.replace(".rule-7", ".rule-seven"),
            "replacement": ["REPL"],
            "match_whitespace": True,
        })
        self.assertFalse(result["success"])
        self.assertIn("content_differs", result["failed_files"][0]["error"])

    def test_several_matching_blocks_are_refused_and_named(self):
        path = os.path.join(self.tmp, "index.css")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("def f():\n    x  = 1\n\ndef g():\n  x  = 1\n")
        result = self._run({"target": "x = 1", "replacement": ["x = 2"], "match_whitespace": True})
        self.assertFalse(result["success"])
        self.assertIn("near lines 2, 5", result["failed_files"][0]["error"])

    def test_the_declared_range_picks_one_block(self):
        path = os.path.join(self.tmp, "index.css")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("def f():\n    x  = 1\n\ndef g():\n  x  = 1\n")
        result = self._run({
            "target": "x = 1", "replacement": ["x = 2"],
            "match_whitespace": True, "start_line": 4, "end_line": 5,
        })
        self.assertTrue(result["success"], result)
        self.assertEqual(self._text("index.css"), "def f():\n    x  = 1\n\ndef g():\nx = 2\n")

    def test_exact_match_still_wins_over_the_opt_in(self):
        new_text, err, _relocation = _apply_hunk_to_text(
            "a = 1\nb = 2\n", "b = 2", "b = 3", match_whitespace=True
        )
        self.assertIsNone(err)
        self.assertEqual(new_text, "a = 1\nb = 3\n")


if __name__ == "__main__":
    unittest.main()
