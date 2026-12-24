import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.graph_engine import CodeGraph, GraphEngine
from tokensafe.review_router import assess_risk


class TestReviewScipRisk(unittest.TestCase):
    def test_removed_public_symbol_with_scip_callers_escalates_tier2(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "billing.py"), "w", encoding="utf-8") as f:
                f.write("def charge(amount):\n    return amount * 100\n")
            with open(os.path.join(tmp, "checkout.py"), "w", encoding="utf-8") as f:
                f.write("def submit(total):\n    return total\n")

            g = CodeGraph(tmp, use_disk_cache=False)
            g.scan(force=True)
            caller = next(k for k in g.file_symbols["checkout.py"] if k.endswith("submit"))
            target = next(k for k in g.file_symbols["billing.py"] if k.endswith("charge"))
            g.add_edge(caller, target, provenance="scip")
            g.scip_doc_hashes["billing.py"] = "abc123"

            raw_diff = (
                "diff --git a/billing.py b/billing.py\n"
                "--- a/billing.py\n"
                "+++ b/billing.py\n"
                "@@ -1,2 +0,0 @@\n"
                "-def charge(amount):\n"
                "-    return amount * 100\n"
            )
            with patch.object(GraphEngine, "get_instance", return_value=g):
                assessment = assess_risk(tmp, raw_diff=raw_diff)

            self.assertEqual(assessment.tier, "tier_2")
            self.assertIn("removed_public_symbol_with_verified_callers", assessment.escalated_by)
            self.assertEqual(assessment.graph_provenance["mode"], "scip")
            self.assertEqual(assessment.graph_provenance["scip_covered_files"], 1)
            bf = next(f for f in assessment.files if f.path == "billing.py")
            self.assertEqual(bf.verified_callers_count, 1)
            self.assertIn("checkout.py", assessment.blast_radius_files)


if __name__ == "__main__":
    unittest.main()
