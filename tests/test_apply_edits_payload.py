"""apply_edits payload shape: arrays for multi-line, range hunks, in-band hint.

The transport failure this guards against happens in the host's JSON parser:
a raw newline inside a JSON string makes the whole call unparseable, so the
schema must advertise arrays and the result must teach the caller in-band.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

import tokensafe.mcp_server as mcp


class TestApplyEditsSchema(unittest.TestCase):
    def _tool(self, tools):
        return next(tool for tool in tools if tool["name"] == "apply_edits")

    def test_both_profiles_accept_arrays_and_targetless_ranges(self):
        for tools in (mcp.TOOLS, mcp.FULL_TOOLS):
            hunk = self._tool(tools)["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]["items"]
            for field in ("target", "replacement"):
                declared = hunk["properties"][field]["type"]
                self.assertIsInstance(declared, list, f"{field} must accept arrays")
                self.assertEqual(set(declared), {"string", "array"}, field)
            # `replacement` is required unless `replacement_file` carries it
            # (the host rejected replacement_file-only hunks before this).
            any_of = hunk.get("anyOf") or []
            self.assertIn({"required": ["replacement"]}, any_of)
            self.assertIn({"required": ["replacement_file"]}, any_of)
            self.assertNotIn("required", hunk, "target is optional for a range hunk")
            self.assertIn("start_line", hunk["properties"])
            self.assertIn("end_line", hunk["properties"])
            self.assertIn("match_whitespace", hunk["properties"])

    def test_both_profiles_show_the_array_and_range_examples(self):
        # Scenario C omits `examples` from default TOOLS to cut per-turn schema tax;
        # FULL_TOOLS keeps the full worked examples.
        examples = self._tool(mcp.FULL_TOOLS)["inputSchema"].get("examples") or []
        hunks = [h for example in examples for edit in example["edits"] for h in edit["hunks"]]
        self.assertTrue(
            any(isinstance(h.get("target"), list) and isinstance(h.get("replacement"), list) for h in hunks),
            "an array-of-lines example must be advertised",
        )
        self.assertTrue(
            any("target" not in h and "start_line" in h and "end_line" in h for h in hunks),
            "a target-less range example must be advertised",
        )


class TestMultilineHint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ts_apply_payload_")
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name
        self.path = os.path.join(self.ws, "app.py")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("a\nb\nc\n")

    def _dispatch(self, hunk, path="app.py", **extra):
        from unittest.mock import MagicMock

        tracker = MagicMock()
        args = {
            "root": self.ws,
            "verify": "off",
            "edits": [{"path": path, "hunks": [hunk]}],
        }
        args.update(extra)
        with mock.patch("tokensafe.mcp_server._get_safe_tracker", return_value=tracker):
            res = mcp._dispatch_tool_call("apply_edits", args)
        events = [call.kwargs.get("event_type") for call in tracker.record_event.call_args_list]
        return res["content"][0]["text"], events

    def test_a_multiline_string_gets_the_in_band_hint(self):
        # The deprecation note is a 5.14.1 behaviour: ask for that policy
        # explicitly so the flip in 5.15 does not rewrite this test's meaning.
        from tokensafe import batch_editor

        with mock.patch.object(batch_editor, "STRING_REPLACEMENT_POLICY", "warn"):
            text, events = self._dispatch({"target": "a\nb", "replacement": "a\nB"})
        self.assertIn("hint:", text)
        self.assertIn("arrays of lines", text)
        self.assertIn("start_line+end_line", text)
        self.assertIn("APPLY_EDITS_MULTILINE_STRING", events)
        # 5.14.1: a string replacement still applies, but says it is deprecated
        # and is counted; the array form does neither.
        # One note per reply: the hint already says what the deprecation note would.
        self.assertNotIn("deprecated: send an array of lines", text)
        self.assertIn("STRING_REPLACEMENT", events)

    def test_arrays_do_not_trigger_the_hint(self):
        text, events = self._dispatch({"target": ["a", "b"], "replacement": ["a", "B"]})
        self.assertNotIn("hint:", text)
        self.assertNotIn("APPLY_EDITS_MULTILINE_STRING", events)
        self.assertNotIn("deprecated: send an array of lines", text)
        self.assertNotIn("STRING_REPLACEMENT", events)

    def test_a_targetless_range_hunk_is_accepted_without_a_hint(self):
        text, events = self._dispatch(
            {"start_line": 1, "end_line": 3, "replacement": ["a", "B", "c"]},
            allow_unread_range=True,
        )
        self.assertIn("Applied", text)
        self.assertNotIn("hint:", text)
        self.assertNotIn("APPLY_EDITS_MULTILINE_STRING", events)


    def test_replacement_file_carries_dense_code_without_escaping(self):
        # Code with quotes and backslashes is what killed five calls on
        # 2026-12-10 before they reached the server: the payload now carries a
        # path, not the source text.
        snippet = os.path.join(self.ws, "snippet.txt")
        with open(snippet, "w", encoding="utf-8") as handle:
            handle.write('say("a\\"b")  # back\\slash\n')
        text, _ = self._dispatch(
            {"start_line": 2, "end_line": 2, "replacement_file": "snippet.txt"},
            allow_unread_range=True,
        )
        self.assertIn("Applied", text)
        with open(self.path, encoding="utf-8") as handle:
            self.assertIn('say("a\\"b")', handle.read())

    def test_hunk_level_allow_unread_range_is_honoured(self):
        with open(os.path.join(self.ws, "big.py"), "w", encoding="utf-8") as handle:
            handle.write("".join(f"line{i}\n" for i in range(1, 121)))
        text, _ = self._dispatch(
            {"start_line": 100, "end_line": 101, "replacement": ["X", "Y"],
             "allow_unread_range": True},
            path="big.py",
        )
        self.assertIn("Applied", text)

    def test_a_missing_replacement_file_is_named(self):
        text, _ = self._dispatch(
            {"start_line": 1, "end_line": 1, "replacement_file": "nope.txt"},
            allow_unread_range=True,
        )
        self.assertIn("replacement_file 'nope.txt' is not readable", text)


class TestMalformedHunkPayloads(unittest.TestCase):
    """Wrong scalar types and a stringified hunks array fail with a named shape."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ts_apply_malformed_")
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name
        self.path = os.path.join(self.ws, "a.py")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")

    def _run(self, edits):
        from tokensafe.batch_editor import execute_batch_edits

        return execute_batch_edits(edits, cwd=self.ws, verify=False, dry_run=True)

    def test_int_target_is_rejected_not_stringified(self):
        res = self._run([{"path": "a.py", "hunks": [{"target": 123, "replacement": "y"}]}])
        self.assertFalse(res["success"])
        self.assertIn("'target' must be a string or an array of lines", res["failed_files"][0]["error"])

    def test_int_replacement_is_rejected_not_written_as_digit(self):
        res = self._run([{"path": "a.py", "hunks": [{"target": "x = 1", "replacement": 5}]}])
        self.assertFalse(res["success"])
        self.assertIn("'replacement' must be a string or an array of lines", res["failed_files"][0]["error"])

    def test_boolean_range_bound_is_rejected(self):
        res = self._run([{"path": "a.py", "hunks": [{"target": "x = 1", "replacement": "z", "start_line": True}]}])
        self.assertFalse(res["success"])
        self.assertIn("must be integers, got a boolean", res["failed_files"][0]["error"])

    def test_stringified_hunks_names_the_parse_failure(self):
        res = self._run([{"path": "a.py", "hunks": "[{\"target\":\"x = 1\",\"replacement\":\"z\"}]"}])
        self.assertFalse(res["success"])
        self.assertIn("'hunks' arrived as a string, not an array", res["failed_files"][0]["error"])

    def test_array_of_lines_still_applies(self):
        res = self._run([{"path": "a.py", "hunks": [{"target": ["x = 1"], "replacement": ["y = 2"]}]}])
        self.assertTrue(res["success"], res)


if __name__ == "__main__":
    unittest.main()
