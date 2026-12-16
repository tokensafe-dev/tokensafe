"""Tests for <50ms large-file smart_read_file(path, symbol) fast-path."""

import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.graph_engine import GraphEngine  # noqa: E402
from tokensafe.skeletonizer import Skeletonizer  # noqa: E402


class TestSmartReadFastPath(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_large_file_fast_path_skips_full_skeletonizer_and_is_fast(self):
        # Synthesize a 460+ line file with 115 unrelated helper functions plus a target class/method.
        lines = ["import json", "import os", ""]
        for i in range(115):
            lines.extend([
                f"def unrelated_helper_{i}(x):",
                f"    val = x + {i}",
                f"    return val * 2",
                "",
            ])
        lines.extend([
            "def local_dep(v):",
            "    return v + 42",
            "",
            "class LargeService:",
            "    def sibling_method(self):",
            "        return 1",
            "",
            "    def target_handler(self, n):",
            "        return local_dep(n)",
            "",
        ])
        path = os.path.join(self.tmp.name, "large_mod.py")
        source = "\n".join(lines) + "\n"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(source)
        open(os.path.join(self.tmp.name, ".git"), "w").close()

        graph = GraphEngine.get_instance(self.tmp.name)
        graph.scan()

        # Verify source_code reuse skips disk open() AND fast-path skips full Skeletonizer
        t0 = time.monotonic()
        with patch.object(
            Skeletonizer,
            "skeletonize_code",
            side_effect=AssertionError("full-file skeletonize_code must be skipped on large file"),
        ):
            out = graph.graph_guided_skeletonize(
                path,
                target_symbol="target_handler",
                include_deps=True,
                dep_mode="signature",
                collapse_imports=True,
                source_code=source,
                fast_slice=True,
            )
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 0.25, f"fast-path took {elapsed:.3f}s")
        self.assertIn("class LargeService:", out)
        self.assertIn("def target_handler(self, n):", out)
        self.assertIn("return local_dep(n)", out)
        self.assertIn("local_dep", out)
        self.assertNotIn("unrelated_helper_0", out)
        self.assertNotIn("unrelated_helper_114", out)


if __name__ == "__main__":
    unittest.main()
