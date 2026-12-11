"""JSON-safe hunk text: target/replacement take a string or an array of lines.

ZCode parses tool arguments before dispatch, so 16 apply_edits calls in
sess_ba3e8135 died as "could not be parsed as JSON" and never reached the
engine (inputLength 1,380-5,636, SyntaxError). Raw newlines inside a JSON
string are the usual cause; an array of lines carries the same payload without
newline escaping, and the engine joins it back into one string.
"""
import os
import shutil
import tempfile
import unittest

from tokensafe.batch_editor import _normalize_hunk_text
from tokensafe.mcp_server import TOOLS, handle_tool_call

SOURCE = 'def a():\n    return "x"\n\n\ndef b():\n    return 2\n'


class ApplyEditsArraysTest(unittest.TestCase):
    def setUp(self):
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_arrays_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        data_dir = os.path.join(self.tmp, "_data")
        os.makedirs(data_dir, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data_dir, "metrics.db")
        self.addCleanup(self._restore_env)
        with open(os.path.join(self.tmp, "app.py"), "w", encoding="utf-8") as handle:
            handle.write(SOURCE)

    def _restore_env(self):
        if self._orig_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._orig_data_dir
        if self._orig_db_path is None:
            os.environ.pop("TOKENSAFE_DB_PATH", None)
        else:
            os.environ["TOKENSAFE_DB_PATH"] = self._orig_db_path

    def read(self):
        with open(os.path.join(self.tmp, "app.py"), encoding="utf-8") as handle:
            return handle.read()

    def test_array_replacement_applies(self):
        result = handle_tool_call("apply_edits", {
            "cwd": self.tmp,
            "edits": [{
                "path": "app.py",
                "hunks": [{
                    "target": 'def a():\n    return "x"',
                    "replacement": ['def a():', '    return "y"'],
                }],
            }],
        })
        text = result["content"][0]["text"]
        self.assertNotIn("isError", result, text)
        self.assertIn('return "y"', self.read())

    def test_array_target_applies(self):
        result = handle_tool_call("apply_edits", {
            "cwd": self.tmp,
            "edits": [{
                "path": "app.py",
                "hunks": [{
                    "target": ["def b():", "    return 2"],
                    "replacement": ["def b():", "    return 20"],
                }],
            }],
        })
        text = result["content"][0]["text"]
        self.assertNotIn("isError", result, text)
        self.assertIn("return 20", self.read())

    def test_mixed_string_target_and_array_replacement(self):
        result = handle_tool_call("apply_edits", {
            "cwd": self.tmp,
            "edits": [{
                "path": "app.py",
                "hunks": [{
                    "target": "def b():\n    return 2",
                    "replacement": ["def b():", "    return 21"],
                }],
            }],
        })
        text = result["content"][0]["text"]
        self.assertNotIn("isError", result, text)
        self.assertIn("return 21", self.read())

    def test_schema_accepts_both_forms_and_says_so(self):
        tool = next(tool for tool in TOOLS if tool["name"] == "apply_edits")
        hunk_props = tool["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]["items"]["properties"]
        for field in ("target", "replacement"):
            self.assertEqual(hunk_props[field]["type"], ["string", "array"])
            self.assertEqual(hunk_props[field]["items"], {"type": "string"})
        self.assertIn("arrays of lines", tool["description"])
        self.assertIn("never a string", tool["description"])
        # The 5.15 rejection rule lives on the parameter description now; the
        # tool description only has to point at the array form (2026-12-11: the
        # retry rule was repeated three times and the schema tax was cut).
        hunks = tool["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]
        self.assertIn("rejected from 5.15", hunks["description"])
        # The JSON-parse-failure recipe stays once, in the tool description
        # (appended by _tighten_apply_edits_schema), not on the parameter too.
        self.assertIn("could not be parsed as JSON", tool["description"])

    def test_line_arrays_join_and_strings_pass_through(self):
        self.assertEqual(_normalize_hunk_text(["a", "b"]), "a\nb")
        self.assertEqual(_normalize_hunk_text("a\nb"), "a\nb")
        self.assertEqual(_normalize_hunk_text(""), "")


if __name__ == "__main__":
    unittest.main()
