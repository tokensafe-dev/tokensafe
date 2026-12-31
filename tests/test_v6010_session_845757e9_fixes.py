"""Regression tests for fixes from session 845757e9 audit."""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from tokensafe import batch_editor
from tokensafe.history_compactor import HistoryCompactor, _apply_transcript_line


class TestV6010Session845757e9Fixes(unittest.TestCase):
    def test_orientation_digest_skips_bare_slash_commands_as_goal(self) -> None:
        steps = [
            {"type": "USER_INPUT", "content": "<USER_REQUEST>\nFix Reddit reply copy in landing\n</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": "README.md"}}]},
            {"type": "USER_INPUT", "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>"},
        ]
        _text, digest = HistoryCompactor.build_orientation_digest(steps, {"README.md"}, set(), [])
        self.assertEqual(digest["active_goal"], "Fix Reddit reply copy in landing")

        # Incremental transcript state fold matches the same rule.
        state = {
            "lines": 0, "steps": 0, "orig_tokens": 0, "key_turns": [],
            "goal": "", "goal_full": "", "fallback_goal": "",
            "last_tool": None, "read_files": [], "edited_files": [],
            "commands": [],
        }
        for step in steps:
            _apply_transcript_line(state, json.dumps(step))
        self.assertEqual(state["goal"], "Fix Reddit reply copy in landing")

        # A slash command WITH real task text must still be preserved.
        steps_with_task = [
            {"type": "USER_INPUT", "content": "<USER_REQUEST>\n/goal Fix broken billing test\n</USER_REQUEST>"},
            {"type": "USER_INPUT", "content": "<USER_REQUEST>\n/clear\n</USER_REQUEST>"},
        ]
        _t2, digest2 = HistoryCompactor.build_orientation_digest(steps_with_task, set(), set(), [])
        self.assertIn("Fix broken billing test", digest2["active_goal"])

    def test_batch_editor_suggests_dict_helper_for_string_catalog_misses(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ts_cat_hint_") as tmp:
            cat_rel = "src/i18n/messages/ru/v2.ts"
            cat_abs = os.path.join(tmp, cat_rel)
            os.makedirs(os.path.dirname(cat_abs), exist_ok=True)
            with open(cat_abs, "w", encoding="utf-8") as fh:
                fh.write("export const v2 = { hello: 'привет' };\n")

            plain_rel = "src/app.ts"
            plain_abs = os.path.join(tmp, plain_rel)
            with open(plain_abs, "w", encoding="utf-8") as fh:
                fh.write("export const a = 1;\n")

            # Empty/missing hunks (bad_schema) on string catalog points to dict helper.
            r_empty = batch_editor.execute_batch_edits(
                edits=[{"path": cat_rel, "hunks": []}], cwd=tmp, verify="off",
            )
            self.assertFalse(r_empty["success"])
            self.assertIn("run_helper(action='dict'", r_empty["failed_files"][0]["error"])

            # Null hunk (json_parse) on string catalog points to dict helper.
            r_null = batch_editor.execute_batch_edits(
                edits=[{"path": cat_rel, "hunks": [None]}], cwd=tmp, verify="off",
            )
            self.assertFalse(r_null["success"])
            self.assertIn("run_helper(action='dict'", r_null["failed_files"][0]["error"])

            # Stringified hunks on string catalog points to dict helper.
            r_str = batch_editor.execute_batch_edits(
                edits=[{"path": cat_rel, "hunks": "[{\"start_line\": 1}]"}], cwd=tmp, verify="off",
            )
            self.assertFalse(r_str["success"])
            self.assertIn("run_helper(action='dict'", r_str["failed_files"][0]["error"])

            # Non-catalog file does NOT include the dict helper hint.
            r_plain = batch_editor.execute_batch_edits(
                edits=[{"path": plain_rel, "hunks": [None]}], cwd=tmp, verify="off",
            )
            self.assertFalse(r_plain["success"])
            self.assertNotIn("run_helper(action='dict'", r_plain["failed_files"][0]["error"])


if __name__ == "__main__":
    unittest.main()
