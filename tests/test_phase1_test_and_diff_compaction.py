"""Phase 1 tests: failure-aware test compaction & two-tier semantic git diff."""
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.diff_slicer import DiffSlicer
from tokensafe.test_failure_compactor import (
    compact_failing_test_output,
    deduplicate_warnings,
    fold_framework_frames,
)
from tokensafe.tokenizer import count_tokens


def _make_pytest_cascade(count: int = 18) -> str:
    blocks = ["============================= test session starts =============================",
              "collected 50 items", "", "=================================== FAILURES ==================================="]
    for i in range(count):
        blocks.extend([
            f"_________________________ test_checkout_case_{i} _________________________",
            "",
            "    def test_checkout_case_" + str(i) + "():",
            "        assert compute_total(100) == 90",
            "src/shop/checkout.py:42: in compute_total",
            "    return apply_discount(amount)",
            "/usr/lib/python3.12/site-packages/pkg_a/core.py:10: in wrap",
            "    return fn()",
            "/usr/lib/python3.12/site-packages/pkg_b/core.py:20: in run",
            "    return fn()",
            "/usr/lib/python3.12/site-packages/pkg_c/core.py:30: in exec",
            "    return fn()",
            "/usr/lib/python3.12/site-packages/pkg_d/core.py:40: in call",
            "    return fn()",
            "E   AssertionError: assert 100 == 90",
            "",
        ])
    blocks.append("=============================== warnings summary ===============================")
    for i in range(25):
        blocks.append(f"src/shop/models.py:{10 + (i % 2)}: DeprecationWarning: old field used")
        blocks.append("  warnings.warn('old field used', DeprecationWarning)")
    blocks.append("=========================== short test summary info ============================")
    for i in range(count):
        blocks.append(f"FAILED tests/test_checkout.py::test_checkout_case_{i} - AssertionError: assert 100 == 90")
    blocks.append(f"======================== {count} failed, 32 passed, 25 warnings in 1.23s ========================")
    return "\n".join(blocks)


class TestPhase1Compaction(unittest.TestCase):
    def test_fold_framework_frames_preserves_project_and_first(self):
        raw = "\n".join([
            "___ test_x ___",
            "  File \"src/app.py\", line 10, in f",
            "  File \"/opt/venv/lib/python3.12/site-packages/a.py\", line 1, in a",
            "  File \"/opt/venv/lib/python3.12/site-packages/b.py\", line 2, in b",
            "  File \"/opt/venv/lib/python3.12/site-packages/c.py\", line 3, in c",
            "  File \"/opt/venv/lib/python3.12/site-packages/d.py\", line 4, in d",
            "  File \"src/util.py\", line 22, in g",
            "E   ValueError: boom",
        ])
        folded, n = fold_framework_frames(raw)
        self.assertGreaterEqual(n, 3)
        self.assertIn("src/app.py", folded)
        self.assertIn("src/util.py", folded)
        self.assertIn("ValueError: boom", folded)
        self.assertIn("framework frames folded", folded)

    def test_deduplicate_warnings(self):
        lines = ["=============================== warnings summary ==============================="]
        for i in range(20):
            lines.append("src/a.py:5: DeprecationWarning: legacy")
            lines.append("  DeprecationWarning: legacy api")
        lines.append("=========================== short test summary info ============================")
        out, removed = deduplicate_warnings("\n".join(lines))
        self.assertGreater(removed, 10)
        self.assertIn("DeprecationWarning", out)
        self.assertIn("unique", out)

    def test_cluster_pytest_cascade_and_delta(self):
        raw = _make_pytest_cascade(18)
        with tempfile.TemporaryDirectory() as td:
            with patch("tokensafe.test_failure_compactor.resolve_data_dir", return_value=td):
                out1, meta1 = compact_failing_test_output(raw, cwd=td, command="pytest -q")
                self.assertTrue(meta1["compacted"])
                self.assertGreaterEqual(meta1["clustered"], 17)
                self.assertIn("test_checkout_case_0", out1)
                self.assertIn("AssertionError", out1)
                self.assertIn("src/shop/checkout.py", out1)
                # Substantial savings (>= 60%)
                self.assertLess(meta1["new_tokens"], meta1["orig_tokens"] * 0.40)

                # Repeat run triggers incremental delta
                out2, meta2 = compact_failing_test_output(raw, cwd=td, command="pytest -q")
                self.assertTrue(meta2["compacted"])
                self.assertIn("Test Delta vs prev run", out2)
                self.assertIn("STILL FAILING", out2)

    def test_diff_slicer_generated_and_two_tier(self):
        parts = []
        # Generated file
        parts.extend([
            "diff --git a/proto/api.pb.go b/proto/api.pb.go",
            "--- a/proto/api.pb.go",
            "+++ b/proto/api.pb.go",
            "@@ -1,2 +1,100 @@",
            "+// Code generated by protoc-gen-go. DO NOT EDIT.",
        ])
        for i in range(99):
            parts.append(f"+var field_{i} = {i}")

        # Formatting/import-reorder file
        parts.extend([
            "diff --git a/src/imports.py b/src/imports.py",
            "--- a/src/imports.py",
            "+++ b/src/imports.py",
            "@@ -1,4 +1,4 @@",
            "-import os",
            "-import sys",
            "+import sys",
            "+import os",
        ])

        # 5 large source/test files to trigger Two-Tier Semantic Diff
        for idx in range(6):
            fpath = f"src/mod_{idx}.py" if idx < 3 else f"tests/test_mod_{idx}.py"
            parts.extend([
                f"diff --git a/{fpath} b/{fpath}",
                f"--- a/{fpath}",
                f"+++ b/{fpath}",
                f"@@ -1,4 +1,50 @@ def handler_{idx}()",
            ])
            for j in range(45):
                parts.append(f"+    line_{j} = compute_{idx}({j})  # payload padding text here")

        raw = "\n".join(parts)
        sliced, orig_t, new_t = DiffSlicer.slice_diff(raw)
        self.assertLess(new_t, orig_t * 0.55)
        self.assertIn("proto/api.pb.go", sliced)
        self.assertIn("Omitted generated/snapshot diff", sliced)
        self.assertIn("formatting/import-reorder hunk", sliced)
        for idx in range(6):
            fpath = f"src/mod_{idx}.py" if idx < 3 else f"tests/test_mod_{idx}.py"
            self.assertIn(fpath, sliced)
        self.assertIn("Two-Tier Semantic Diff", sliced)


if __name__ == "__main__":
    unittest.main()
