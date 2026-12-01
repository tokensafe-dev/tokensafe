"""Crash-safe writes: temp -> fsync -> replace, and a failed replace keeps the old bytes."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.atomic_io import write_atomic, write_text_atomic


class AtomicWriteTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tokensafe_atomic_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "target.py")

    def test_writes_the_payload_and_preserves_the_mode(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("old\n")
        os.chmod(self.path, 0o640)
        write_text_atomic(self.path, "new\n")
        with open(self.path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "new\n")
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o640)

    def test_a_failed_replace_leaves_the_original_intact_and_no_temp_file(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("original\n")
        with patch("tokensafe.atomic_io.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                write_text_atomic(self.path, "new\n")
        with open(self.path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "original\n")
        leftovers = [name for name in os.listdir(self.dir) if name.startswith(".tokensafe_atomic_")]
        self.assertEqual(leftovers, [])

    def test_fsync_runs_before_the_rename(self):
        calls = []
        real_replace = os.replace

        def replace(src, dst):
            calls.append("replace")
            return real_replace(src, dst)

        def fsync(fd):
            calls.append("fsync")

        with patch("tokensafe.atomic_io.os.replace", side_effect=replace), \
                patch("tokensafe.atomic_io.os.fsync", side_effect=fsync):
            write_text_atomic(self.path, "durable\n")
        self.assertIn("fsync", calls)
        self.assertLess(calls.index("fsync"), calls.index("replace"))

    def test_bytes_are_written_verbatim(self):
        payload = "\ufeffvalue = 1\r\n".encode("utf-8")
        write_atomic(self.path, payload)
        with open(self.path, "rb") as handle:
            self.assertEqual(handle.read(), payload)


if __name__ == "__main__":
    unittest.main()
