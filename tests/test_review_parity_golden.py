"""Unified Python <-> Go parity golden verification."""

import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.review_contracts import (  # noqa: E402
    canonical_policy_hash,
    decision_problems,
    verify_chain,
)
from tokensafe.review_outcomes import compute_stats  # noqa: E402
from tokensafe.review_policy import DEFAULT_CRITICAL_PATHS, load_config_from_dict  # noqa: E402
from tokensafe.review_router import _is_critical_path, assess_risk  # noqa: E402
from tokensafe.review_rules import evaluate_rule_patches  # noqa: E402


class TestReviewParityGolden(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = os.path.join(PROJECT_ROOT, "tests", "fixtures", "review_parity_golden.json")
        with open(fixture, "r", encoding="utf-8") as fh:
            cls.golden = json.load(fh)
        schema_path = os.path.join(PROJECT_ROOT, "schemas", "review-decision.schema.json")
        with open(schema_path, "r", encoding="utf-8") as fh:
            cls.decision_schema = json.load(fh)

    def test_canonical_policy_hashes_match(self):
        for case in self.golden["policy_hashes"]:
            cfg = load_config_from_dict(case["override"], source="defaults")
            self.assertEqual(canonical_policy_hash(cfg), case["expected_hash"], case["name"])

    def test_decision_chain_and_schema_parity(self):
        chain = self.golden["decision_chain"]
        self.assertEqual(verify_chain(chain), [])
        req_fields = set(self.decision_schema["required"])
        for rec in chain:
            self.assertEqual(decision_problems(rec), [])
            self.assertTrue(req_fields.issubset(rec.keys()))

    def test_pr_tier_and_noise_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, ".git"), "w").close()
            for case in self.golden["pr_tier_cases"]:
                name = case["name"]
                if "ignore_files" in case:
                    hits_ignored = evaluate_rule_patches(case["ignore_files"], packs=case["packs"])
                    self.assertEqual([h["id"] for h in hits_ignored], [], f"{name}: comment/SVG should not trigger")
                    hits_real = evaluate_rule_patches(case["hit_files"], packs=case["packs"])
                    self.assertIn(case["expect_rule"], [h["id"] for h in hits_real], name)
                    continue

                if case.get("truncated"):
                    # In Python, assess_risk takes raw_diff; truncated PR handling is tested via Go & rule parity.
                    continue

                diff_chunks = []
                for f in case["files"]:
                    p = f["path"]
                    diff_chunks.append(f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n{f['patch']}")
                res = assess_risk(tmp, raw_diff="".join(diff_chunks))
                if "expect_tier" in case:
                    self.assertEqual(res.tier, case["expect_tier"], name)
                if "expect_max_tier" in case:
                    rank = {"tier_0": 0, "tier_1": 1, "tier_2": 2}
                    self.assertLessEqual(rank[res.tier], rank[case["expect_max_tier"]], name)
                for p in case.get("expect_critical") or []:
                    self.assertTrue(any(p in hit for hit in res.critical_paths_hit), f"{name}: {res.critical_paths_hit}")
                if case.get("expect_critical_empty"):
                    for f in case["files"]:
                        self.assertEqual(_is_critical_path(f["path"], DEFAULT_CRITICAL_PATHS), [], f"{name}: {f['path']}")

    def test_stats_and_roi_parity(self):
        small = self.golden["stats_and_roi"]["small_estimated"]
        got_small = compute_stats(small["decisions"], small["outcomes"], min_sample=small["min_sample"])
        exp_small = small["expected"]
        self.assertEqual(got_small["roi"]["basis"], exp_small["basis"])
        self.assertEqual(got_small["tier_0_precision"], exp_small["tier_0_precision"])
        self.assertEqual(got_small["tier_0_dirty"], exp_small["tier_0_dirty"])
        self.assertEqual(got_small["false_escalation_rate"], exp_small["false_escalation_rate"])
        self.assertEqual(got_small["roi"]["minutes_saved_per_pr"], exp_small["minutes_saved_per_pr"])

        big = self.golden["stats_and_roi"]["measured_with_dirty"]
        decs, outs = [], []
        for i in range(big["tier0_count"]):
            decs.append({"decision_id": f"t0_{i}", "tier": "tier_0"})
            outs.append({
                "decision_id": f"t0_{i}",
                "state": "merged",
                "time_to_merge_seconds": 120,
                "reverted": bool(big["dirty_first_tier0"] and i == 0),
                "hotfix": False,
                "incident": False,
            })
        for i in range(big["tier1_count"]):
            decs.append({"decision_id": f"t1_{i}", "tier": "tier_1"})
            outs.append({
                "decision_id": f"t1_{i}",
                "state": "merged",
                "time_to_merge_seconds": 1020,
                "returned": False,
                "changes_requested": 1,
                "review_comments": 2,
            })
        got_big = compute_stats(decs, outs, min_sample=big["min_sample"])
        exp_big = big["expected"]
        self.assertEqual(got_big["roi"]["basis"], exp_big["basis"])
        self.assertEqual(got_big["tier_0_precision"], exp_big["tier_0_precision"])
        self.assertEqual(got_big["tier_0_dirty"], exp_big["tier_0_dirty"])
        self.assertEqual(got_big["false_escalation_rate"], exp_big["false_escalation_rate"])
        self.assertEqual(got_big["roi"]["baseline_minutes"], exp_big["baseline_minutes"])
        self.assertEqual(got_big["roi"]["tier_0_minutes"], exp_big["tier_0_minutes"])
        self.assertEqual(got_big["roi"]["minutes_saved_per_pr"], exp_big["minutes_saved_per_pr"])
        self.assertEqual(got_big["roi"]["estimated_total_minutes"], exp_big["estimated_total_minutes"])


if __name__ == "__main__":
    unittest.main()
