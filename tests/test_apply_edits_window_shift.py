"""After `apply_edits`, the diff baseline must be the post-edit file.

A read stores a raw baseline for `diff_since`; an edit used to leave the old
one in place, so the session compared the next read against text the client no
longer held. The edit response now carries `ver=<hex>` per file and the
baseline is refreshed from the bytes on disk.
"""

import hashlib
import os
import re
import shutil
import tempfile
import unittest

from tokensafe import read_baseline
from tokensafe.mcp_server import _mcp_session_id, handle_tool_call

SOURCE = "alpha\nbeta\ngamma\ndelta\nepsilon\n"


class BaselineAfterApplyEditsTest(unittest.TestCase):
    def setUp(self):
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_baseline_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        data_dir = os.path.join(self.tmp, "_data")
        os.makedirs(data_dir, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data_dir, "metrics.db")
        self.addCleanup(self._restore_env)
        self.path = os.path.join(self.tmp, "app.py")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(SOURCE)

    def _restore_env(self):
        for key, value in (
            ("TOKENSAFE_DATA_DIR", self._orig_data_dir),
            ("TOKENSAFE_DB_PATH", self._orig_db_path),
        ):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _text(self, result):
        return result["content"][0]["text"]

    def _apply(self, hunks):
        return handle_tool_call("apply_edits", {
            "cwd": self.tmp,
            "edits": [{"path": "app.py", "hunks": hunks}],
            "verify": "off",
        })

    def test_baseline_is_the_post_edit_text(self):
        self._text(handle_tool_call("smart_read_file", {"path": self.path}))
        out = self._text(self._apply([{
            "target": ["gamma"],
            "replacement": ["gamma", "gamma-inserted-1", "gamma-inserted-2"],
        }]))
        match = re.search(r"ver=([0-9a-f]{12})", out)
        self.assertIsNotNone(match, out)

        with open(self.path, "rb") as fh:
            on_disk = fh.read()
        row = read_baseline.get(_mcp_session_id(), self.path)
        self.assertIsNotNone(row, "apply_edits did not store a baseline")
        self.assertEqual(row["sha256"], hashlib.sha256(on_disk).hexdigest())
        self.assertEqual(row["sha256"][:12], match.group(1))
        self.assertIn("gamma-inserted-2", row["content"])

    def test_post_edit_version_reads_as_unchanged(self):
        self._text(handle_tool_call("smart_read_file", {"path": self.path}))
        out = self._text(self._apply([{
            "target": ["beta"],
            "replacement": ["beta", "beta-2"],
        }]))
        ver = re.search(r"ver=([0-9a-f]{12})", out).group(1)
        reread = self._text(handle_tool_call(
            "smart_read_file", {"path": self.path, "diff_since": f"ver={ver}"}
        ))
        self.assertIn("[TS: unchanged]", reread)

    def test_created_file_gets_a_baseline_too(self):
        new_path = os.path.join(self.tmp, "created.py")
        out = self._text(handle_tool_call("apply_edits", {
            "cwd": self.tmp,
            "edits": [{"path": "created.py", "create": "one\ntwo\nthree\n"}],
            "verify": "off",
        }))
        ver = re.search(r"ver=([0-9a-f]{12})", out)
        self.assertIsNotNone(ver, out)
        row = read_baseline.get(_mcp_session_id(), new_path)
        self.assertIsNotNone(row, "a created file left no baseline")
        self.assertEqual(row["sha256"][:12], ver.group(1))


if __name__ == "__main__":
    unittest.main()
