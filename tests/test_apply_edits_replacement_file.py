"""`replacement_file` must never be read as "delete the lines".

The schema requires `replacement`, so a caller that supplies a file sends an
empty string beside it. The normalizer used to enter the file branch only when
`replacement` was absent, and an empty string then meant "delete": on
2026-12-12 that silently removed the rule item, a CHANGELOG section and two
test blocks. These tests pin the fixed semantics.
"""

import os
import tempfile
import unittest
from unittest import mock

import tokensafe.mcp_server as mcp
from tokensafe import batch_editor


class NormalizeHunksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ts_replacement_file_")
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name
        self.snippet = os.path.join(self.ws, "snip.txt")
        with open(self.snippet, "w", encoding="utf-8") as handle:
            handle.write("B")

    def _edits(self, hunk):
        return [{"path": "app.py", "hunks": [dict(hunk)]}]

    def test_an_empty_replacement_with_a_file_takes_the_file(self):
        edits = self._edits({"start_line": 2, "end_line": 2,
                             "replacement": "", "replacement_file": "snip.txt"})
        warnings = []
        error = batch_editor._normalize_hunks(edits, base_dir=self.ws, warnings=warnings)
        self.assertIsNone(error)
        self.assertEqual(edits[0]["hunks"][0]["replacement"], "B")
        self.assertEqual(warnings, [])

    def test_a_file_wins_over_inline_text_and_says_so(self):
        edits = self._edits({"target": "a", "replacement": "zzz",
                             "replacement_file": "snip.txt"})
        warnings = []
        error = batch_editor._normalize_hunks(edits, base_dir=self.ws, warnings=warnings)
        self.assertIsNone(error)
        # The inline string is still the deprecated form, so it warns too; the
        # point here is that the file wins and the caller is told why.
        codes = {item["code"] for item in warnings}
        self.assertIn("REPLACEMENT_FILE_WINS", codes)

    def test_the_reject_policy_accepts_an_empty_replacement_beside_a_file(self):
        edits = self._edits({"start_line": 2, "end_line": 2,
                             "replacement": "", "replacement_file": "snip.txt"})
        warnings = []
        with mock.patch.object(batch_editor, "STRING_REPLACEMENT_POLICY", "reject"):
            error = batch_editor._normalize_hunks(edits, base_dir=self.ws, warnings=warnings)
        self.assertIsNone(error)
        self.assertEqual(edits[0]["hunks"][0]["replacement"], "B")
        self.assertEqual(warnings, [])

    def test_an_empty_replacement_without_a_file_still_deletes(self):
        edits = self._edits({"start_line": 2, "end_line": 2, "replacement": ""})
        warnings = []
        error = batch_editor._normalize_hunks(edits, base_dir=self.ws, warnings=warnings)
        self.assertIsNone(error)
        self.assertEqual(edits[0]["hunks"][0]["replacement"], "")

    def test_an_unreadable_file_is_an_error(self):
        edits = self._edits({"replacement": "", "replacement_file": "missing.txt"})
        error = batch_editor._normalize_hunks(edits, base_dir=self.ws, warnings=[])
        self.assertIn("is not readable", error)


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ts_replacement_e2e_")
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name
        self.path = os.path.join(self.ws, "app.py")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("a\nb\nc\n")
        with open(os.path.join(self.ws, "snip.txt"), "w", encoding="utf-8") as handle:
            handle.write("B")

    def test_the_file_content_reaches_the_target_line(self):
        tracker = mock.MagicMock()
        args = {
            "root": self.ws,
            "verify": "off",
            "edits": [{
                "path": "app.py",
                "hunks": [{"start_line": 2, "end_line": 2,
                           "replacement": "", "replacement_file": "snip.txt"}],
            }],
        }
        with mock.patch("tokensafe.mcp_server._get_safe_tracker", return_value=tracker):
            res = mcp._dispatch_tool_call("apply_edits", args)
        text = res["content"][0]["text"]
        self.assertIn("Applied", text)
        with open(self.path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "a\nB\nc\n")


if __name__ == "__main__":
    unittest.main()
