"""Hunks in one batch address the original file, whatever earlier hunks did to it."""
import os
import tempfile
import unittest

from tokensafe.batch_editor import execute_batch_edits, plan_move_range


def _lines(n):
    return "".join(f"L{i}\n" for i in range(1, n + 1))


class TestBatchLineOrigins(unittest.TestCase):
    def run_edit(self, text, hunks):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.txt")
            with open(path, "w", newline="") as fh:
                fh.write(text)
            result = execute_batch_edits([{"path": "a.txt", "hunks": hunks}], cwd=tmp, verify="off")
            with open(path, newline="") as fh:
                return result, fh.read()

    def assert_only_line_replaced(self, text, hunks, line, new):
        result, out = self.run_edit(text, hunks)
        self.assertTrue(result["success"], result.get("error"))
        rows = out.replace("\r\n", "\n").split("\n")
        self.assertIn(new, rows)
        before = text.replace("\r\n", "\n").split("\n")
        self.assertEqual([r for r in before if r not in rows], [line])

    RANGE_30 = {"start_line": 30, "end_line": 30, "replacement": ["NEW"]}

    def test_wide_window_then_range(self):
        self.assert_only_line_replaced(_lines(100), [
            {"start_line": 1, "end_line": 100, "target": "L80\n", "replacement": ["L80", "a", "b", ""]},
            self.RANGE_30], "L30", "NEW")

    def test_plain_hunk_after_a_shift_then_range(self):
        self.assert_only_line_replaced(_lines(100), [
            {"start_line": 10, "end_line": 10, "replacement": ["L10"] + ["x"] * 50},
            {"target": "L20\n", "replacement": ["L20", "y", "y", ""]},
            self.RANGE_30], "L30", "NEW")

    def test_replace_all_then_range(self):
        text = _lines(100).replace("L5\n", "TT\n").replace("L60\n", "TT\n")
        for line in (30, 70):
            with self.subTest(line=line):
                self.assert_only_line_replaced(text, [
                    {"target": "TT", "replacement": ["TT", "zz"], "replace_all": True},
                    {"start_line": line, "end_line": line, "replacement": ["NEW"]}], f"L{line}", "NEW")

    def test_lf_target_in_crlf_file_then_range(self):
        self.assert_only_line_replaced(_lines(100).replace("\n", "\r\n"), [
            {"target": "L5\nL6", "replacement": ["L5", "q", "q", "L6"]}, self.RANGE_30], "L30", "NEW")

    def test_overlapping_ranges_are_rejected_untouched(self):
        result, out = self.run_edit(_lines(12), [
            {"start_line": 2, "end_line": 6, "replacement": ["A"]},
            {"start_line": 4, "end_line": 5, "replacement": ["B"]}])
        self.assertFalse(result["success"])
        self.assertIn("already changed line 4", result["error"])
        self.assertEqual(out, _lines(12))

    def test_move_before_a_blank_line_keeps_it(self):
        text = "a\nb\nc\n\nd\n"
        hunks, error = plan_move_range(text, 1, 1, 4)
        self.assertIsNone(error)
        self.assertEqual(self.run_edit(text, hunks)[1], "b\nc\na\n\nd\n")


if __name__ == "__main__":
    unittest.main()
