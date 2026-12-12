"""Payload caps and create+overwrite similarity guard for apply_edits."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import batch_editor
from tokensafe.batch_editor import execute_batch_edits


class TestBatchLimits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_batch_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "app.py")
        self.content = "\n".join(f"def fn_{i}():\n    return {i}" for i in range(40))
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(self.content)

    def test_create_overwrite_similar_file_allowed_by_default(self):
        # The payload was generated before the check runs: metered, not rejected.
        result = execute_batch_edits(
            [{"path": "app.py", "create": self.content + "\n# note\n", "overwrite": True}],
            cwd=self.tmp,
        )
        self.assertTrue(result["success"], result)

    def test_create_overwrite_similar_file_rejected_under_enforce(self):
        with patch.dict(os.environ, {"TOKENSAFE_OUTPUT_GUARD": "enforce"}):
            result = execute_batch_edits(
                [{"path": "app.py", "create": self.content + "\n# note\n", "overwrite": True}],
                cwd=self.tmp,
            )
        self.assertFalse(result["success"])
        self.assertIn("Output Guard", result["failed_files"][0]["error"])

    def test_create_overwrite_guard_kill_switch(self):
        with patch.dict(os.environ, {"TOKENSAFE_CREATE_OVERWRITE_GUARD": "0"}):
            result = execute_batch_edits(
                [{"path": "app.py", "create": self.content + "\n# note\n", "overwrite": True}],
                cwd=self.tmp,
            )
        self.assertTrue(result["success"])

    def test_replacement_cap(self):
        with patch.object(batch_editor, "MAX_REPLACEMENT_CHARS", 10):
            result = execute_batch_edits(
                [{"path": "new.py", "create": "x" * 50}], cwd=self.tmp
            )
        self.assertFalse(result["success"])
        self.assertIn("cap", result["failed_files"][0]["error"])

    def test_hunk_count_cap(self):
        with patch.object(batch_editor, "MAX_HUNKS_PER_FILE", 1):
            result = execute_batch_edits(
                [{
                    "path": "app.py",
                    "hunks": [
                        {"target": "def fn_0():\n    return 0", "replacement": ["def fn_0():", "    return 100"]},
                        {"target": "def fn_1():\n    return 1", "replacement": ["def fn_1():", "    return 101"]},
                    ],
                }],
                cwd=self.tmp,
            )
        self.assertFalse(result["success"])
        self.assertIn("cap", result["failed_files"][0]["error"])

    def test_batch_payload_cap(self):
        with patch.object(batch_editor, "MAX_BATCH_CHARS", 20):
            result = execute_batch_edits(
                [{
                    "path": "app.py",
                    "hunks": [{"target": "def fn_0():\n    return 0", "replacement": ["def fn_0():", "    return 9"]}],
                }],
                cwd=self.tmp,
            )
        self.assertFalse(result["success"])
        self.assertIn("payload", result["error"].lower())

    def test_created_file_is_world_readable_like_a_normal_source_file(self):
        result = execute_batch_edits(
            [{"path": "created.py", "create": "value = 1\n"}], cwd=self.tmp
        )
        self.assertTrue(result["success"], result)
        mode = os.stat(os.path.join(self.tmp, "created.py")).st_mode & 0o777
        self.assertEqual(mode, 0o644)

    def test_wide_hunk_is_metered_not_warned(self):
        replacement = [line for i in range(40) for line in (f'def fn_{i}():', f'    return {i + 100}')]
        result = execute_batch_edits(
            [{'path': 'app.py', 'hunks': [{'target': ['def fn_0():', '    return 0'], 'replacement': replacement}]}],
            cwd=self.tmp,
        )
        self.assertTrue(result['success'])
        # Metered, never warned: the old warning pushed wide hunks away right
        # after the write guard denied the same rewrite. The array form is the
        # one that carries no deprecation note.
        self.assertEqual(result['warnings'], [])
        self.assertEqual(result['wide_rewrites'], 1)


if __name__ == "__main__":
    unittest.main()
