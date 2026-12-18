"""apply_edits single-file shorthand: a top-level `path` fills edits that omit one.

ZCode validates MCP tool input against the advertised inputSchema *before* it
dispatches, so a model that wrote `{path, edits:[{hunks}]}` was rejected with
`InputValidationError: The required parameter 'edits[0].path' is missing` and had
to re-emit the whole payload (6 of 14 apply_edits calls in sess_ba3e8135). The
schema now advertises the shorthand and the handler normalises it.
"""
import os
import shutil
import tempfile
import unittest

from tokensafe.mcp_server import TOOLS, handle_tool_call

SOURCE = """def a():
    return 1


def b():
    return 2
"""


class ApplyEditsShorthandTest(unittest.TestCase):
    def setUp(self):
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_shorthand_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        data_dir = os.path.join(self.tmp, "_data")
        os.makedirs(data_dir, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data_dir, "metrics.db")
        self.path = os.path.join(self.tmp, "app.py")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(SOURCE)

    def tearDown(self):
        if self._orig_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._orig_data_dir
        if self._orig_db_path is None:
            os.environ.pop("TOKENSAFE_DB_PATH", None)
        else:
            os.environ["TOKENSAFE_DB_PATH"] = self._orig_db_path

    def read(self, name="app.py"):
        with open(os.path.join(self.tmp, name), encoding="utf-8") as handle:
            return handle.read()

    def test_top_level_path_fills_every_edit_that_omits_one(self):
        result = handle_tool_call(
            "apply_edits",
            {
                "cwd": self.tmp,
                "path": "app.py",
                "edits": [
                    {"hunks": [{"target": "def a():\n    return 1", "replacement": ["def a():", "    return 10"]}]},
                    {"hunks": [{"target": "def b():\n    return 2", "replacement": ["def b():", "    return 20"]}]},
                ],
            },
        )
        text = result["content"][0]["text"]
        self.assertNotIn("isError", result, text)
        self.assertIn("Applied 1 file(s)", text)
        self.assertEqual(self.read(), "def a():\n    return 10\n\n\ndef b():\n    return 20\n")

    def test_explicit_per_edit_path_wins_over_the_shorthand(self):
        with open(os.path.join(self.tmp, "other.py"), "w", encoding="utf-8") as handle:
            handle.write(SOURCE)
        result = handle_tool_call(
            "apply_edits",
            {
                "cwd": self.tmp,
                "path": "app.py",
                "edits": [
                    {"hunks": [{"target": "def a():\n    return 1", "replacement": ["def a():", "    return 11"]}]},
                    {
                        "path": "other.py",
                        "hunks": [{"target": "def b():\n    return 2", "replacement": ["def b():", "    return 22"]}],
                    },
                ],
            },
        )
        text = result["content"][0]["text"]
        self.assertNotIn("isError", result, text)
        self.assertIn("Applied 2 file(s)", text)
        self.assertIn("return 11", self.read())
        self.assertIn("return 22", self.read("other.py"))

    def test_missing_path_everywhere_gets_a_named_error(self):
        result = handle_tool_call(
            "apply_edits",
            {
                "cwd": self.tmp,
                "edits": [{"hunks": [{"target": "def a():\n    return 1", "replacement": ["def a():", "    return 9"]}]}],
            },
        )
        text = result["content"][0]["text"]
        self.assertTrue(result.get("isError"), text)
        self.assertIn("edits[0].path is required", text)
        self.assertEqual(self.read(), SOURCE)

    def test_schema_advertises_the_shorthand(self):
        tool = next(tool for tool in TOOLS if tool["name"] == "apply_edits")
        props = tool["inputSchema"]["properties"]
        self.assertIn("path", props)
        self.assertIn("shorthand", props["path"]["description"])
        self.assertIn("edits=[{path, hunks:[{target, replacement}]}]", tool["description"])
        # The host must accept an edit object without `path` (the shorthand fills it);
        # a truly missing path is rejected by the handler with a named error.
        self.assertNotIn("required", props["edits"]["items"])
        # `target` is optional (v5.8.0): a hunk may name start_line+end_line instead.
        # The replacement may arrive inline or via replacement_file: the schema
        # requires one of the two (anyOf), not `replacement` alone.
        hunk_schema = props["edits"]["items"]["properties"]["hunks"]["items"]
        self.assertNotIn("required", hunk_schema)
        self.assertIn({"required": ["replacement"]}, hunk_schema.get("anyOf", []))
        self.assertIn({"required": ["replacement_file"]}, hunk_schema.get("anyOf", []))
        self.assertIn("match_whitespace", props["edits"]["items"]["properties"]["hunks"]["items"]["properties"])


    def test_single_edit_alias_with_cwd_fills_path(self):
        for key in ("file", "filename", "target_file"):
            with self.subTest(alias=key):
                with open(self.path, "w", encoding="utf-8") as handle:
                    handle.write(SOURCE)
                result = handle_tool_call(
                    "apply_edits",
                    {
                        "cwd": self.tmp,
                        key: "app.py",
                        "edits": [{"hunks": [{"target": "def a():\n    return 1", "replacement": ["def a():", "    return 7"]}]}],
                    },
                )
                text = result["content"][0]["text"]
                self.assertNotIn("isError", result, text)
                self.assertIn("return 7", self.read())

    def test_ambiguous_alias_names_both_fixes_and_retry_payload(self):
        result = handle_tool_call(
            "apply_edits",
            {
                "cwd": self.tmp,
                "file": "app.py",
                "filename": "other.py",
                "edits": [{"hunks": [{"target": "def a():\n    return 1", "replacement": ["def a():", "    return 8"]}]}],
            },
        )
        self.assertTrue(result.get("isError"))
        text = result["content"][0]["text"]
        self.assertIn("edits[0].path", text)
        self.assertIn("top-level `path`", text)
        self.assertIn("Retry with:", text)

    def test_missing_file_hints_a_known_root_without_absolute_paths(self):
        from tokensafe.workspace_roots import known_roots, reset_roots
        prev = known_roots()
        self.addCleanup(reset_roots, prev)
        other_root = tempfile.mkdtemp(prefix="tokensafe_wrong_cwd_")
        self.addCleanup(shutil.rmtree, other_root, ignore_errors=True)
        reset_roots([self.tmp])
        result = handle_tool_call(
            "apply_edits",
            {
                "cwd": other_root,
                "edits": [{"path": "app.py", "hunks": [{"target": "return 1", "replacement": ["return 9"]}]}],
            },
        )
        self.assertTrue(result.get("isError"))
        text = result["content"][0]["text"]
        self.assertIn("does not exist", text)
        self.assertIn("did you mean 'app.py'", text)
        self.assertNotIn("base_dir=", text)
        self.assertNotIn("real_base=", text)
        self.assertNotIn(os.path.realpath(self.tmp), text)
        self.assertNotIn(os.path.realpath(other_root), text)

    def test_missing_file_auto_resolves_a_unique_nested_match_in_the_workspace(self):
        # The session case: `path` omitted a repo prefix, so the file sat one level
        # down. A unique match under the workspace is applied there, with a warning.
        base = tempfile.mkdtemp(prefix="tokensafe_nested_")
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        os.makedirs(os.path.join(base, "pkg"), exist_ok=True)
        nested = os.path.join(base, "pkg", "app.py")
        with open(nested, "w", encoding="utf-8") as handle:
            handle.write(SOURCE)
        from tokensafe.workspace_roots import reset_roots
        self.addCleanup(reset_roots, [])
        reset_roots([])
        result = handle_tool_call(
            "apply_edits",
            {
                "cwd": base,
                "edits": [{"path": "app.py", "hunks": [{"target": "return 1", "replacement": ["return 3"]}]}],
            },
        )
        text = result["content"][0]["text"]
        self.assertFalse(result.get("isError"), text)
        self.assertIn("resolved to 'pkg/app.py'", text)
        with open(nested, encoding="utf-8") as handle:
            self.assertIn("return 3", handle.read())

if __name__ == "__main__":
    unittest.main()
