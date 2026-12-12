"""apply_edits reports where each hunk landed and the new file version.

Audit §7.21: a caller that edits by hunks needs the hunk -> line map (line
shifts and relocations) and the post-write content hash, otherwise the next
call has to re-read the file just to learn where it stands.
"""

import hashlib
import os
import shutil
import tempfile
import unittest

from tokensafe.batch_editor import execute_batch_edits

SOURCE = 'def a():\n    return 1\n\n\ndef b():\n    return 2\n'


class ApplyEditsReportTest(unittest.TestCase):
    def setUp(self):
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db_path = os.environ.get("TOKENSAFE_DB_PATH")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_report_")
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

    def _read(self):
        with open(os.path.join(self.tmp, "app.py"), encoding="utf-8") as handle:
            return handle.read()

    def _apply(self, edits, **kwargs):
        return execute_batch_edits(edits, cwd=self.tmp, **kwargs)

    def test_each_hunk_reports_its_lines_and_the_new_version(self):
        payload = self._apply([{
            "path": "app.py",
            "hunks": [
                {"target": "    return 1", "replacement": ["    value = 1", "    return value"]},
                {"target": "    return 2", "replacement": ["    value = 2", "    return value"]},
            ],
        }])
        self.assertTrue(payload.get("success"), payload)
        applied = payload["applied_files"][0]
        self.assertEqual(applied["version"], hashlib.sha256(self._read().encode("utf-8")).hexdigest())
        shifts = applied.get("line_shifts") or []
        self.assertEqual([s["hunk"] for s in shifts], [1, 2])
        first = shifts[0]
        self.assertEqual(first["start"], 2)
        self.assertEqual(first["end"], 2, "end is where the target sat")
        self.assertEqual(first["lines"], 2, "the replacement occupies two lines")
        self.assertEqual(first["delta"], 1)
        # The second hunk is reported where it landed *after* the first shift
        # (line 6 in the original file, line 7 once hunk 1 added a line).
        self.assertEqual(shifts[1]["start"], 7)

    def test_a_target_less_range_hunk_reports_the_lines_it_replaced(self):
        # A range hunk cannot name its block back: the report carries the
        # lines it actually replaced, so the edit is never silent.
        payload = self._apply([{
            "path": "app.py",
            "hunks": [{"start_line": 2, "end_line": 3, "replacement": ["    return 7"]}],
        }])
        self.assertTrue(payload.get("success"), payload)
        applied = payload["applied_files"][0]
        self.assertEqual(applied.get("range_hunks"), [{"hunk": 1, "start_line": 2, "end_line": 3}])
        self.assertEqual(self._read().split("\n")[1:3], ["    return 7", ""])

    def test_a_relocated_hunk_is_reported_with_its_number(self):
        payload = self._apply([{
            "path": "app.py",
            "hunks": [{
                "target": "    return 2",
                "replacement": ["    return 20"],
                "start_line": 1,
                "end_line": 2,
            }],
        }])
        self.assertTrue(payload.get("success"), payload)
        applied = payload["applied_files"][0]
        relocated = applied.get("relocated") or []
        self.assertEqual(len(relocated), 1)
        self.assertEqual(relocated[0]["hunk"], 1)
        self.assertIn("actual_line", relocated[0])

    def test_dry_run_reports_the_version_it_would_write(self):
        payload = self._apply([{
            "path": "app.py",
            "hunks": [{"target": "    return 1", "replacement": ["    return 10"]}],
        }], dry_run=True)
        info = payload["applied_files"][0]
        self.assertTrue(info.get("dry_run"))
        expected = SOURCE.replace("    return 1", "    return 10")
        self.assertEqual(info["version"], hashlib.sha256(expected.encode("utf-8")).hexdigest())
        self.assertEqual(self._read(), SOURCE, "dry_run must not touch the file")


if __name__ == "__main__":
    unittest.main()
