"""A marker-less file in the OS temp dir (or ~) must not trigger a recursive
scan of that whole directory: on macOS the temp dir held ~48k entries and
CodeGraph.scan ran for 8+ minutes inside a single hook call."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import graph_engine
from tokensafe.graph_engine import CodeGraph, _is_unbounded_root


class TestUnboundedRoot(unittest.TestCase):
    def test_classification(self):
        self.assertTrue(_is_unbounded_root(tempfile.gettempdir()))
        self.assertTrue(_is_unbounded_root(os.path.expanduser("~")))
        self.assertTrue(_is_unbounded_root(os.sep))
        d = tempfile.mkdtemp(prefix="tokensafe_proj_")
        try:
            self.assertFalse(_is_unbounded_root(d))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_scan_of_unbounded_root_is_one_level_deep(self):
        root = tempfile.mkdtemp(prefix="tokensafe_fake_tmp_")
        try:
            with open(os.path.join(root, "top.py"), "w") as f:
                f.write("def top():\n    return 1\n")
            nested = os.path.join(root, "someone_elses_dir", "deep")
            os.makedirs(nested)
            with open(os.path.join(nested, "nested.py"), "w") as f:
                f.write("def nested():\n    return 2\n")

            with patch.object(graph_engine, "_is_unbounded_root", lambda p: os.path.realpath(p) == os.path.realpath(root)):
                files, _, _ = CodeGraph(root, use_disk_cache=False)._plan_scan(True)
            self.assertEqual(files, {"top.py"})

            files_normal, _, _ = CodeGraph(root, use_disk_cache=False)._plan_scan(True)
            self.assertIn("someone_elses_dir/deep/nested.py", files_normal)
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
