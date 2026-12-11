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
        self.assertEqual(hunks, [{"start_line": 2, "end_line": 4, "replacement": ""}])
        # Deleting every line is a truncation, not an edit.
        self.assertIsNone(plan_delete_range("a\nb\n", 1, 2)[0])
        self.assertIn("every line", plan_delete_range("a\nb\n", 1, 2)[1])
        self.assertIn("Inverted", plan_delete_range("a\nb\nc\n", 3, 2)[1])
        self.assertIn("outside file length", plan_delete_range("a\n", 5, 6)[1])

    def test_move_range_down_up_and_inside(self):
        text = "a\nb\nc\nd\ne\n"
        down, err = plan_move_range(text, 1, 2, 5)
        self.assertIsNone(err)
        self.assertEqual(down[0], {"start_line": 1, "end_line": 2, "replacement": ""})
        self.assertEqual(down[1]["replacement"], "a\nb\ne")
        up, err = plan_move_range(text, 4, 5, 1)
        self.assertIsNone(err)
        self.assertEqual(up[1]["replacement"], "d\ne\na")
        inside, err = plan_move_range(text, 2, 3, 3)
        self.assertIsNone(inside)
        self.assertIn("outside the moved block", err)
        # Appending after EOF replaces the last line (the engine rejects inverted ranges).
        tail, err = plan_move_range(text, 1, 1, 6)
        self.assertIsNone(err)
        self.assertEqual(tail[1], {"start_line": 5, "end_line": 5, "replacement": "e\na"})

    def test_rename_symbol_boundaries_and_rejects(self):
        hunks, err = plan_rename_symbol("foo foobar\nx = foo()\n", "foo", "bar")
        self.assertIsNone(err)
        self.assertEqual(len(hunks), 2)
        self.assertEqual(hunks[0]["replacement"], "bar foobar")
        self.assertEqual(hunks[1]["replacement"], "x = bar()")
        self.assertIsNone(plan_rename_symbol("x = bar()\n", "foo", "bar")[0])
        self.assertIn("no identifier-boundary", plan_rename_symbol("x\n", "foo", "bar")[1])
        self.assertIn("identifier-shaped", plan_rename_symbol("x\n", "foo bar", "baz")[1])
        self.assertIn("must differ", plan_rename_symbol("x\n", "foo", "foo")[1])
        # A replacement containing regex metacharacters is inserted literally.
        literal, err = plan_rename_symbol("foo-x = foo\n", "foo", "a$b")
        self.assertIsNone(err)
        self.assertEqual(literal[0]["replacement"], "a$b-x = a$b")

    def test_the_schema_states_the_constraint_instead_of_only_in_the_error(self):
        """A model pays a call to learn this from the error; the schema must say it.

        On 2026-12-11 seven rename_symbol calls were spent renaming a version
        string (5.15.0 -> 5.14.1): `old`/`new` were bare `{'type': 'string'}`,
        the [A-Za-z_$] rule lived only in the rejection text.
        """
        from tokensafe.mcp_server import FULL_TOOLS, TOOLS
        for tools in (TOOLS, FULL_TOOLS):
            tool = next(item for item in tools if item["name"] == "rename_symbol")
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

    def test_schemas_are_advertised_in_both_profiles(self):
        compact = {tool["name"]: tool for tool in m.TOOLS}
        full = {tool["name"]: tool for tool in m.FULL_TOOLS}
        for name in ("edit_file", "delete_range", "move_range", "rename_symbol"):
            self.assertIn(name, compact)
            self.assertIn(name, full)
        self.assertTrue(compact["delete_range"]["annotations"]["destructiveHint"])
        self.assertTrue(compact["move_range"]["annotations"]["destructiveHint"])
        self.assertFalse(compact["rename_symbol"]["annotations"]["destructiveHint"])

    def test_bare_edit_file_stays_a_host_native_name(self):
        # The host's own `edit_file` must not be counted as a TokenSafe MCP call.
        self.assertEqual(normalize_mcp_tool("edit_file"), "")
        self.assertEqual(normalize_mcp_tool("mcp__tokensafe__edit_file"), "edit_file")
        self.assertEqual(normalize_mcp_tool("tokensafe:delete_range"), "delete_range")


if __name__ == "__main__":
    unittest.main()
