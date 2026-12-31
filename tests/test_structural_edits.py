import os
import tempfile
import unittest

from tokensafe import mcp_server as m
from tokensafe.batch_editor import plan_delete_range, plan_move_range, plan_rename_symbol
from tokensafe.protocol_enforcement import normalize_mcp_tool


class PlannersTest(unittest.TestCase):
    def test_delete_range_clamps_refuses_all_and_inverts(self):
        hunks, err = plan_delete_range("a\nb\nc\nd\n", 2, 99)
        self.assertIsNone(err)
        self.assertEqual(hunks, [{"start_line": 2, "end_line": 4, "replacement": []}])
        # Deleting every line is a truncation, not an edit.
        self.assertIsNone(plan_delete_range("a\nb\n", 1, 2)[0])
        self.assertIn("every line", plan_delete_range("a\nb\n", 1, 2)[1])
        self.assertIn("Inverted", plan_delete_range("a\nb\nc\n", 3, 2)[1])
        self.assertIn("outside file length", plan_delete_range("a\n", 5, 6)[1])

    def test_planners_emit_arrays_of_lines_not_strings(self):
        """`replacement` as a string is rejected from 5.15; a planner must not emit it.

        Under STRING_REPLACEMENT_POLICY='reject' every structural tool failed on
        every call, because plan_delete_range/plan_move_range/plan_rename_symbol
        joined their hunks into one string (found 2026-12-11).
        """
        for hunks, err in (
            plan_delete_range("a\nb\nc\n", 2, 2),
            plan_move_range("a\nb\nc\nd\n", 1, 2, 4),
            plan_rename_symbol("foo foobar\nx = foo()\n", "foo", "bar"),
        ):
            self.assertIsNone(err)
            for hunk in hunks:
                self.assertIsInstance(hunk["replacement"], list, hunk)
                for line in hunk["replacement"]:
                    self.assertIsInstance(line, str, hunk)
        # The block path of rename_symbol (>150 changed lines) is an array too.
        wide = "\n".join(f"foo_{i} = foo" for i in range(200)) + "\n"
        hunks, err = plan_rename_symbol(wide, "foo", "bar")
        self.assertIsNone(err)
        self.assertIsInstance(hunks[0]["replacement"], list)

    def test_move_range_down_up_and_inside(self):
        text = "a\nb\nc\nd\ne\n"
        down, err = plan_move_range(text, 1, 2, 5)
        self.assertIsNone(err)
        self.assertEqual(down[0], {"start_line": 1, "end_line": 2, "replacement": []})
        self.assertEqual(down[1]["replacement"], ["a", "b", "e"])
        up, err = plan_move_range(text, 4, 5, 1)
        self.assertIsNone(err)
        self.assertEqual(up[1]["replacement"], ["d", "e", "a"])
        inside, err = plan_move_range(text, 2, 3, 3)
        self.assertIsNone(inside)
        self.assertIn("outside the moved block", err)
        # Appending after EOF replaces the last line (the engine rejects inverted ranges).
        tail, err = plan_move_range(text, 1, 1, 6)
        self.assertIsNone(err)
        self.assertEqual(tail[1], {"start_line": 5, "end_line": 5, "replacement": ["e", "a"]})

    def test_rename_symbol_boundaries_and_rejects(self):
        hunks, err = plan_rename_symbol("foo foobar\nx = foo()\n", "foo", "bar")
        self.assertIsNone(err)
        self.assertEqual(len(hunks), 2)
        self.assertEqual(hunks[0]["replacement"], ["bar foobar"])
        self.assertEqual(hunks[1]["replacement"], ["x = bar()"])
        self.assertIsNone(plan_rename_symbol("x = bar()\n", "foo", "bar")[0])
        self.assertIn("no identifier-boundary", plan_rename_symbol("x\n", "foo", "bar")[1])
        self.assertIn("identifier-shaped", plan_rename_symbol("x\n", "foo bar", "baz")[1])
        self.assertIn("must differ", plan_rename_symbol("x\n", "foo", "foo")[1])
        # A replacement containing regex metacharacters is inserted literally.
        literal, err = plan_rename_symbol("foo-x = foo\n", "foo", "a$b")
        self.assertIsNone(err)
        self.assertEqual(literal[0]["replacement"], ["a$b-x = a$b"])

    def test_the_schema_states_the_constraint_instead_of_only_in_the_error(self):
        """A model pays a call to learn this from the error; the schema must say it.

        On 2026-12-11 seven rename_symbol calls were spent renaming a version
        string (5.15.0 -> 5.14.1): `old`/`new` were bare `{'type': 'string'}`,
        the [A-Za-z_$] rule lived only in the rejection text.
        """
        from tokensafe.mcp_server import FULL_TOOLS, TOOLS
        # Default TOOLS folds rename into apply_edits (op='rename'); keep the [A-Za-z_$] rule on both.
        apply_tool = next(item for item in TOOLS if item["name"] == "apply_edits")
        item_props = apply_tool["inputSchema"]["properties"]["edits"]["items"]["properties"]
        for field in ("old", "new"):
            self.assertIn("[A-Za-z_$]", item_props[field]["description"], field)
        self.assertIn("op=delete|move|rename", apply_tool["description"])
        tool = next(item for item in FULL_TOOLS if item["name"] == "rename_symbol")
        props = tool["inputSchema"]["properties"]
        for field in ("old", "new"):
            self.assertIn("[A-Za-z_$]", props[field]["description"], field)
        self.assertIn("apply_edits", tool["description"])
        self.assertIn("ersion strings", tool["description"])
        self.assertEqual(sorted(props), ["cwd", "dry_run", "new", "old", "path", "root", "verify"])
        # And the rejection still explains the same rule.
        self.assertIn("[A-Za-z_$][A-Za-z0-9_$]*", plan_rename_symbol("x\n", "5.15.0", "5.14.1")[1])


class HandlerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "notes.md")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("alpha\nbravo\ncharlie\ndelta\n")

    def call(self, name, **args):
        payload = {"root": self.tmp.name, "verify": "off"}
        payload.update(args)
        res = m.handle_tool_call(name, payload)
        text = res["content"][0]["text"] if isinstance(res.get("content"), list) else str(res)
        return res, text

    def read(self):
        with open(self.path, encoding="utf-8") as fh:
            return fh.read()

    def test_delete_range_carries_no_source_text(self):
        res, text = self.call("delete_range", path="notes.md", start=2, end=3)
        self.assertFalse(res.get("isError"), text)
        self.assertEqual(self.read(), "alpha\ndelta\n")

    def test_move_range_reorders(self):
        res, text = self.call("move_range", path="notes.md", **{"from": 4, "to": 4, "dest": 1})
        self.assertFalse(res.get("isError"), text)
        self.assertEqual(self.read(), "delta\nalpha\nbravo\ncharlie\n")

    def test_rename_symbol_replaces_whole_words(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("alpha bet\nclalpha\n")
        res, text = self.call("rename_symbol", path="notes.md", old="alpha", new="omega")
        self.assertFalse(res.get("isError"), text)
        self.assertEqual(self.read(), "omega bet\nclalpha\n")

    def test_edit_file_is_the_flat_single_file_form(self):
        res, text = self.call(
            "edit_file", path="notes.md",
            hunks=[{"start_line": 1, "end_line": 1, "replacement": ["ALPHA"]}],
        )
        self.assertFalse(res.get("isError"), text)
        self.assertEqual(self.read(), "ALPHA\nbravo\ncharlie\ndelta\n")

    def test_missing_file_is_an_actionable_error(self):
        res, text = self.call("delete_range", path="nope.md", start=1, end=1)
        self.assertTrue(res.get("isError"))
        self.assertIn("file not found", text)

    def test_whole_file_delete_is_refused(self):
        res, text = self.call("delete_range", path="notes.md", start=1, end=4)
        self.assertTrue(res.get("isError"))
        self.assertIn("refusing to delete every line", text)


class SubdirectoryPathTest(unittest.TestCase):
    """A relative path with a directory must resolve from the workspace root.

    `_resolve_project_root` reads a top-level `path` as the project directory and
    converts a file to its dirname, so the editors resolved `<root>/src/app.py`
    as `<root>/src/src/app.py` and failed with "file not found" (2026-12-11).
    HandlerTest above never caught it: its file sits in the root, and the bare
    filename happened to work.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.rel = os.path.join("src", "deep", "app.py")
        self.path = os.path.join(self.root, self.rel)
        os.makedirs(os.path.dirname(self.path))
        self._write("alpha\nbravo\ncharlie\ndelta\n")
        # A host spawns the MCP server with cwd in the workspace root. That is
        # what let the bug hide: _resolve_project_root then returned the file's
        # dirname as the root instead of this one, and the doubled path failed.
        original = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, original)

    def _write(self, body):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(body)

    def _read(self):
        with open(self.path, encoding="utf-8") as fh:
            return fh.read()

    def call(self, name, root=False, **args):
        """root=False exercises the path the bug hit: workspace resolution only.

        Default True would hide the defect, because an explicit root bypasses
        _resolve_project_root entirely.
        """
        payload = {"verify": "off"}
        if root:
            payload["root"] = self.root
        payload.update(args)
        res = m.handle_tool_call(name, payload)
        text = res["content"][0]["text"] if isinstance(res.get("content"), list) else str(res)
        return res, text

    def test_every_editor_accepts_a_relative_path_with_a_directory(self):
        # Each iteration builds a FRESH payload: _normalize_hunks joins arrays in
        # place, so reusing one dict sends a string on the second pass and only
        # a strict policy notices.
        cases = (
            ("delete_range", lambda: {"start": 2, "end": 3}, "alpha\ndelta\n"),
            ("move_range", lambda: {"from": 4, "to": 4, "dest": 1}, "delta\nalpha\nbravo\ncharlie\n"),
            ("rename_symbol", lambda: {"old": "alpha", "new": "omega"}, "omega\nbravo\ncharlie\ndelta\n"),
            ("edit_file", lambda: {"hunks": [{"start_line": 1, "end_line": 1, "replacement": ["ALPHA"]}]},
             "ALPHA\nbravo\ncharlie\ndelta\n"),
        )
        for name, make_args, expected in cases:
            for explicit_root in (False, True):
                self._write("alpha\nbravo\ncharlie\ndelta\n")
                res, text = self.call(name, root=explicit_root, path=self.rel, **make_args())
                self.assertFalse(res.get("isError"), f"{name} (root={explicit_root}): {text}")
                self.assertEqual(self._read(), expected, f"{name} (root={explicit_root})")

    def test_apply_edits_top_level_path_shorthand_accepts_a_directory(self):
        res, text = self.call(
            "apply_edits", path=self.rel,
            edits=[{"hunks": [{"target": ["bravo"], "replacement": ["BRAVO"]}]}],
        )
        self.assertFalse(res.get("isError"), text)
        self.assertEqual(self._read(), "alpha\nBRAVO\ncharlie\ndelta\n")
    def test_the_retry_hint_names_the_workspace_root_not_the_file_directory(self):
        res, text = self.call("delete_range", path=os.path.join("src", "nope.md"), start=1, end=1)
        self.assertTrue(res.get("isError"))
        self.assertIn("file not found", text)
        # The hint must not send the caller back to <root>/src, which cannot work.
        self.assertNotIn(os.path.join(self.root, "src") + '", "path"', text)


class RejectPolicyTest(unittest.TestCase):
    """The structural tools must survive STRING_REPLACEMENT_POLICY='reject' (5.15).

    Only the string form was covered before, so the planners could have shipped
    a policy flip that broke all three tools on every call.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "notes.md")
        self._write("alpha\nbravo\ncharlie\ndelta\n")

    def _write(self, body):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(body)

    def _read(self):
        with open(self.path, encoding="utf-8") as fh:
            return fh.read()

    def test_planners_apply_under_reject(self):
        from unittest.mock import patch

        from tokensafe import batch_editor

        cases = (
            ("delete_range", {"start": 2, "end": 3}, "alpha\ndelta\n"),
            ("move_range", {"from": 4, "to": 4, "dest": 1}, "delta\nalpha\nbravo\ncharlie\n"),
            ("rename_symbol", {"old": "alpha", "new": "omega"}, "omega\nbravo\ncharlie\ndelta\n"),
        )
        for name, args, expected in cases:
            self._write("alpha\nbravo\ncharlie\ndelta\n")
            with patch.object(batch_editor, "STRING_REPLACEMENT_POLICY", "reject"):
                res = m.handle_tool_call(name, dict({"path": "notes.md", "root": self.tmp.name,
                                                     "verify": "off"}, **args))
            text = res["content"][0]["text"]
            self.assertFalse(res.get("isError"), f"{name} under reject: {text}")
            self.assertEqual(self._read(), expected, name)
            self.assertNotIn("deprecated", text, name)

    def test_schemas_are_advertised_in_both_profiles(self):
        compact = {tool["name"]: tool for tool in m.TOOLS}
        full = {tool["name"]: tool for tool in m.FULL_TOOLS}
        # Default profile consolidates structural edits into apply_edits (op=delete|move|rename);
        # FULL_TOOLS keeps the standalone tool schemas for compatibility.
        self.assertIn("apply_edits", compact)
        self.assertTrue(compact["apply_edits"]["annotations"]["destructiveHint"])
        self.assertTrue(compact["apply_edits"].get("title"))
        op_enum = compact["apply_edits"]["inputSchema"]["properties"]["edits"]["items"]["properties"]["op"]["enum"]
        self.assertEqual(op_enum, ["delete", "move", "rename", "rename_workspace"])
        for name in ("edit_file", "delete_range", "move_range", "rename_symbol"):
            self.assertNotIn(name, compact)
            self.assertIn(name, full)
        self.assertTrue(full["delete_range"]["annotations"]["destructiveHint"])
        self.assertTrue(full["move_range"]["annotations"]["destructiveHint"])
        self.assertTrue(full["rename_symbol"]["annotations"]["destructiveHint"])
        for name in ("apply_edits", "edit_file", "rename_symbol", "delete_range", "move_range"):
            # Top-level title is the spec field (annotations.title is deprecated).
            self.assertTrue(full[name].get("title"), name)

    def test_apply_edits_structural_ops_delete_move_rename(self):
        self._write("alpha\nbeta\ngamma\nfoo = 1\nfoobar = 2\n")
        # Rename identifier via apply_edits op='rename' (respects word boundaries).
        res = m.handle_tool_call("apply_edits", {
            "root": self.tmp.name, "verify": "off", "allow_unread_range": True,
            "edits": [{"path": "notes.md", "op": "rename", "old": "foo", "new": "baz"}],
        })
        self.assertFalse(res.get("isError"), res)
        self.assertEqual(self._read(), "alpha\nbeta\ngamma\nbaz = 1\nfoobar = 2\n")
        # Non-identifier rename fails fast with replace_all hint.
        bad = m.handle_tool_call("apply_edits", {
            "root": self.tmp.name, "verify": "off",
            "edits": [{"path": "notes.md", "op": "rename", "old": "5.15.0", "new": "5.14.1"}],
        })
        self.assertTrue(bad.get("isError"))
        self.assertIn("replace_all", bad["content"][0]["text"])
        # Combining op with hunks is rejected.
        combo = m.handle_tool_call("apply_edits", {
            "root": self.tmp.name, "verify": "off",
            "edits": [{"path": "notes.md", "op": "delete", "start": 1, "end": 1, "hunks": [{"target": ["x"], "replacement": ["y"]}]}],
        })
        self.assertTrue(combo.get("isError"))
        # Delete and move via op.
        res = m.handle_tool_call("apply_edits", {
            "root": self.tmp.name, "verify": "off", "allow_unread_range": True,
            "edits": [{"path": "notes.md", "op": "move", "from": 3, "to": 3, "dest": 1}],
        })
        self.assertFalse(res.get("isError"), res)
        self.assertEqual(self._read(), "gamma\nalpha\nbeta\nbaz = 1\nfoobar = 2\n")
        res = m.handle_tool_call("apply_edits", {
            "root": self.tmp.name, "verify": "off", "allow_unread_range": True,
            "edits": [{"path": "notes.md", "op": "delete", "start": 1, "end": 2}],
        })
        self.assertFalse(res.get("isError"), res)
        self.assertEqual(self._read(), "beta\nbaz = 1\nfoobar = 2\n")

    def test_bare_edit_file_stays_a_host_native_name(self):
        # The host's own `edit_file` must not be counted as a TokenSafe MCP call.
        self.assertEqual(normalize_mcp_tool("edit_file"), "")
        self.assertEqual(normalize_mcp_tool("mcp__tokensafe__edit_file"), "edit_file")
        self.assertEqual(normalize_mcp_tool("tokensafe:delete_range"), "delete_range")


if __name__ == "__main__":
    unittest.main()
