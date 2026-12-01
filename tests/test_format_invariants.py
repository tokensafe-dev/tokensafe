"""Format-invariant gate and exact-recovery anchor tests."""

import json
import os
import tempfile
import unittest

from tokensafe import format_invariants as invariants
from tokensafe.stash import retrieve_block


class TestFormatInvariants(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.tmp.name, "data")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)

    def test_no_inflation_guard_rejects_longer_replacement(self):
        self.assertIsNone(invariants.gate("short raw", "a much longer replacement"))

    def test_json_summary_gets_exact_recovery_anchor(self):
        raw = json.dumps({"items": [{"id": i, "name": f"row-{i}"} for i in range(200)]})
        compacted = "200 rows; ids 0..199; keys: id, name"
        gated = invariants.gate(raw, compacted)
        self.assertIsNotNone(gated)
        self.assertIn('run_helper(action="expand"', gated)
        hash8 = gated.split("#", 1)[1][:8]
        self.assertEqual(retrieve_block(hash8), raw)

    def test_valid_json_replacement_passes(self):
        raw = json.dumps({"a": 1, "b": [1, 2, 3]}, indent=2)
        compacted = json.dumps({"a": 1, "b": [1, 2, 3]})
        self.assertEqual(invariants.gate(raw, compacted), compacted)

    def test_diff_with_a_dropped_line_is_rejected(self):
        raw = (
            "diff --git a/a.py b/a.py\n"
            "--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,3 @@\n"
            "-old_value = 1\n+new_value = 2\n context = 3\n"
        )
        compacted = "diff --git a/a.py b/a.py\n@@ -1,3 +1,3 @@\n+new_value = 2\n"
        self.assertIsNone(invariants.gate(raw, compacted))

    def test_table_without_header_is_rejected(self):
        raw = "| id | name |\n| --- | --- |\n| 1 | alpha |\n| 2 | beta |\n"
        compacted = "| 1 | alpha |\n| 2 | beta |\n"
        self.assertIsNone(invariants.gate(raw, compacted))

    def test_source_without_declarations_is_rejected(self):
        raw = "def alpha():\n    return 1\n\ndef beta():\n    return 2\n\ndef gamma():\n    return 3\n"
        compacted = "return 1\nreturn 2\nreturn 3\n"
        self.assertIsNone(invariants.gate(raw, compacted))

    def test_plain_log_compaction_passes_without_anchor(self):
        raw = "\n".join(f"progress step {i} ok" for i in range(200))
        compacted = "progress steps 0..199 ok"
        self.assertEqual(invariants.gate(raw, compacted), compacted)

    def test_classification(self):
        self.assertEqual(invariants.classify_output('{"a": 1}'), invariants.KIND_JSON)
        self.assertEqual(invariants.classify_output("diff --git a/x b/x\n@@ -1 +1 @@\n"), invariants.KIND_DIFF)
        self.assertEqual(
            invariants.classify_output("| a | b |\n| --- | --- |\n| 1 | 2 |\n"),
            invariants.KIND_TABLE,
        )
        self.assertEqual(
            invariants.classify_output("def a():\n    pass\ndef b():\n    pass\ndef c():\n    pass\n"),
            invariants.KIND_SOURCE,
        )


if __name__ == "__main__":
    unittest.main()
