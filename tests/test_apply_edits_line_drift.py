"""apply_edits line drift: hunk ranges address the ORIGINAL text, not the evolving one.

An agent copies start_line/end_line from a read result. Applying hunk 1 first used
to shift the text under every later hunk, so a range that named lines 3..3 could
silently edit the occurrence that lived on line 5. A relocated unique target must
be reported, and line numbers must count ``\\n`` only (splitlines also breaks on
``\\x0c``/``\\x85``/U+2028).
"""
import os
import shutil
import tempfile
import unittest

from tokensafe.mcp_server import handle_tool_call


class ApplyEditsLineDriftTest(unittest.TestCase):
    def setUp(self):
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_line_drift_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        data_dir = os.path.join(self.tmp, "_data")
        os.makedirs(data_dir, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data_dir, "metrics.db")
        self.path = os.path.join(self.tmp, "app.txt")

    def tearDown(self):
        if self._orig_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._orig_data_dir
        if self._orig_db_path is None:
            os.environ.pop("TOKENSAFE_DB_PATH", None)
        else:
            os.environ["TOKENSAFE_DB_PATH"] = self._orig_db_path

    def write(self, content):
        with open(self.path, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)

    def read(self):
        with open(self.path, encoding="utf-8", newline="") as handle:
            return handle.read()

    def apply(self, hunks):
        return handle_tool_call(
            "apply_edits",
            {"cwd": self.tmp, "edits": [{"path": "app.txt", "hunks": hunks}]},
        )

    def ok_text(self, result):
        text = result["content"][0]["text"]
        self.assertNotIn("isError", result, text)
        return text

    def test_hunk_ranges_are_resolved_against_the_original_text(self):
        # x = 1 lives on line 3 and line 5; hunk 1 removes lines 1-2.
        self.write("a\nb\nx = 1\nc\nx = 1\n")
        result = self.apply([
            {"target": "a\nb\n", "replacement": [""], "start_line": 1, "end_line": 2},
            {"target": "x = 1", "replacement": ["x = 2"], "start_line": 3, "end_line": 3},
        ])
        self.ok_text(result)
        # The original line 3 changed; the occurrence that was on line 5 survived.
        self.assertEqual(self.read(), "x = 2\nc\nx = 1\n")

    def test_a_second_entry_for_the_same_file_also_uses_original_coordinates(self):
        self.write("a\nb\nx = 1\nc\nx = 1\n")
        result = handle_tool_call(
            "apply_edits",
            {
                "cwd": self.tmp,
                "edits": [
                    {"path": "app.txt", "hunks": [
                        {"target": "a\nb\n", "replacement": [""], "start_line": 1, "end_line": 2},
                    ]},
                    {"path": "app.txt", "hunks": [
                        {"target": "x = 1", "replacement": ["x = 2"], "start_line": 3, "end_line": 3},
                    ]},
                ],
            },
        )
        self.ok_text(result)
        self.assertEqual(self.read(), "x = 2\nc\nx = 1\n")

    def test_a_relocated_unique_target_is_reported_with_its_real_line(self):
        self.write("one\ntwo\nthree\nfour\nkeep me\n")
        result = self.apply([
            {
                "target": "keep me\n",
                "replacement": ["kept", ""],
                "start_line": 1,
                "end_line": 2,
            },
        ])
        text = self.ok_text(result)
        self.assertIn("kept\n", self.read())
        self.assertIn("lived on line 5", text)
        self.assertIn("declared 1..2", text)

    def test_line_numbers_count_newlines_only(self):
        # splitlines() would split "b\x0cc" into two lines and shift line 3 to "c".
        self.write("a\nb\x0cc\nx = 1\nx = 1\n")
        result = self.apply([
            {"target": "x = 1", "replacement": ["x = 2"], "start_line": 3, "end_line": 3},
        ])
        self.ok_text(result)
        self.assertEqual(self.read(), "a\nb\x0cc\nx = 2\nx = 1\n")


if __name__ == "__main__":
    unittest.main()
