"""Property-style checks for the slicers (stdlib random, fixed seeds).

These are not example tests: each draws many inputs from a seeded generator and
asserts the invariant that must hold for every one of them — a skeleton of valid
Python still parses, a read window stays inside the file, and a sliced diff keeps
every changed line. A failure prints the seed so it is reproducible.
"""

import ast
import os
import random
import shutil
import tempfile
import unittest

from tokensafe.diff_slicer import DiffSlicer
from tokensafe.skeletonizer import Skeletonizer
from tokensafe.slicer import ToolSlicer


def _python_module(rng: random.Random) -> str:
    lines = ["import os", "from typing import Any", ""]
    for index in range(rng.randint(8, 30)):
        lines.append(f"def fn_{index}(value: Any) -> Any:")
        for step in range(rng.randint(2, 8)):
            lines.append(f"    value = value + {step}")
        lines.append("    return value")
        lines.append("")
    return "\n".join(lines) + "\n"


class SkeletonPropertyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tokensafe_prop_skel_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def test_a_skeleton_of_valid_python_still_parses(self):
        rng = random.Random(20261130)
        produced = 0
        for index in range(40):
            source = _python_module(rng)
            # Below MIN_SKELETON_LINES the read path intentionally returns the file.
            source = source + ("# padding\n" * 320)
            path = os.path.join(self.dir, f"module_{index}.py")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(source)
            skeleton_path, original_tokens, skeleton_tokens = Skeletonizer.get_skeleton_file(path)
            if skeleton_path is None:
                continue
            produced += 1
            with open(skeleton_path, encoding="utf-8") as handle:
                skeleton = handle.read()
            ast.parse(skeleton)  # a broken skeleton must fail loudly, seed included
            self.assertLessEqual(skeleton_tokens, original_tokens)
        self.assertGreater(produced, 0, "no sample reached the skeleton threshold")


class ReadWindowPropertyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tokensafe_prop_slicer_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def test_every_window_stays_inside_the_file(self):
        rng = random.Random(20261130)
        for index in range(60):
            total = rng.randint(20, 900)
            path = os.path.join(self.dir, f"window_{index}.py")
            with open(path, "w", encoding="utf-8") as handle:
                for line in range(1, total + 1):
                    handle.write(f"value_{line} = {line}\n")
            args = {"Path": path}
            if rng.random() < 0.5:
                args["StartLine"] = rng.randint(1, total)
            if rng.random() < 0.5:
                args["EndLine"] = rng.randint(1, total)
            optimized, _metrics = ToolSlicer.optimize_read_file(args, context_hint="")
            start = optimized.get("StartLine", 1)
            end = optimized.get("EndLine", total)
            self.assertGreaterEqual(start, 1)
            self.assertLessEqual(end, total)
            self.assertLessEqual(start, end)


class DiffPropertyTest(unittest.TestCase):
    def test_a_sliced_diff_keeps_every_changed_line(self):
        rng = random.Random(20261130)
        for index in range(40):
            added, removed = [], []
            body = []
            for line in range(rng.randint(3, 40)):
                kind = rng.choice(["ctx", "add", "del"])
                marker = f"line_{index}_{line}"
                if kind == "add":
                    added.append(marker)
                    body.append(f"+{marker}")
                elif kind == "del":
                    removed.append(marker)
                    body.append(f"-{marker}")
                else:
                    body.append(f" {marker}")
            raw = (
                "diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n"
                f"@@ -1,{len(body)} +1,{len(body)} @@\n"
                + "\n".join(body) + "\n"
            )
            sliced, _original, _kept = DiffSlicer.slice_diff(raw)
            for marker in added + removed:
                self.assertIn(marker, sliced, f"seed 20261130 lost {marker}")


if __name__ == "__main__":
    unittest.main()
