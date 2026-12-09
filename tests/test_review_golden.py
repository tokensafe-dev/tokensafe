"""Shared Review Gatekeeper parity corpus.

One fixture drives the engine (this test) and the hosted Go App
(``tokensafe-api/pkg/services/review_golden_test.go``). The corpus is copied to
the API repo because the two repositories are released independently; when both
checkouts are siblings the copies are compared byte-for-byte so drift fails CI.

Run: python3 -m unittest tests.test_review_golden
"""

from __future__ import annotations

import json
import os
import unittest

from tokensafe.file_kinds import (
    is_doc_like,
    is_infra_like,
    is_policy_file,
    is_test_like,
    matches_any,
)
from tokensafe.review_contracts import STAGES, decision_action
from tokensafe.review_outcomes import compute_stats
from tokensafe.review_policy import load_config_from_dict
from tokensafe.review_rules import escalate_tier, evaluate_rule_patches

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "review_golden", "contract.json")
API_COPY = os.path.join(
    os.path.dirname(__file__), "..", "..", "tokensafe-api", "pkg", "services", "testdata", "review_golden.json"
)


def _load() -> dict:
    with open(FIXTURE, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _stats_records(case: dict):
    decisions = []
    outcomes = []
    tier0 = case["tier0"]
    for idx in range(int(tier0["count"])):
        decision_id = f"t0-{idx}"
        decisions.append({"decision_id": decision_id, "tier": "tier_0"})
        outcomes.append(
            {
                "decision_id": decision_id,
                "state": "merged",
                "time_to_merge_seconds": int(tier0["minutes"]) * 60,
                "reverted": idx < int(tier0.get("dirty", 0)),
                "hotfix": False,
                "incident": False,
            }
        )
    tier1 = case["tier1"]
    for idx in range(int(tier1["count"])):
        decision_id = f"t1-{idx}"
        decisions.append({"decision_id": decision_id, "tier": "tier_1"})
        outcomes.append(
            {
                "decision_id": decision_id,
                "state": "merged",
                "time_to_merge_seconds": int(tier1["minutes"]) * 60,
                "returned": idx < int(tier1.get("returned", 0)),
                "changes_requested": int(tier1.get("changes_requested", 0)),
                "review_comments": int(tier1.get("comments", 0)),
            }
        )
    return decisions, outcomes


class ReviewGoldenCorpus(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.corpus = _load()

    def test_corpus_version(self) -> None:
        self.assertEqual(self.corpus.get("version"), 2)

    def test_actions_match_contract(self) -> None:
        for case in self.corpus["actions"]:
            got = decision_action(
                case["stage"], case["mode"], case["tier"], case["gate_passed"], case["freeze"]
            )
            self.assertEqual(
                got,
                case["expect"],
                f"action mismatch for {case}: got {got}",
            )

    def test_stage_enum_covers_corpus(self) -> None:
        for case in self.corpus["actions"]:
            if case["stage"] in STAGES:
                continue
            # Unknown stages are a deliberate "none" case, never a crash.
            self.assertEqual(case["expect"], "none")

    def test_policy_normalization(self) -> None:
        for case in self.corpus["policies"]:
            cfg = load_config_from_dict(case["input"])
            rollout = cfg["rollout"]
            expect = case["expect"]
            self.assertEqual(cfg["mode"], expect["mode"], case["name"])
            self.assertEqual(rollout["stage"], expect["stage"], case["name"])
            self.assertEqual(
                bool(rollout.get("legacy_full_migrated")), expect["legacy_full_migrated"], case["name"]
            )
            if "approval_requires_codeowner" in expect:
                self.assertEqual(
                    bool(rollout.get("approval_requires_codeowner")),
                    expect["approval_requires_codeowner"],
                    case["name"],
                )

    def test_file_classification(self) -> None:
        for case in self.corpus["files"]:
            path = case["path"]
            self.assertEqual(is_doc_like(path), case["doc"], f"doc: {path}")
            self.assertEqual(is_test_like(path), case["test"], f"test: {path}")
            self.assertEqual(is_infra_like(path), case["infra"], f"infra: {path}")
            self.assertEqual(is_policy_file(path), case["policy"], f"policy: {path}")

    def test_critical_paths(self) -> None:
        for case in self.corpus["critical_paths"]:
            self.assertEqual(
                matches_any(case["path"], case["patterns"]),
                case["expect"],
                f"critical: {case['path']} {case['patterns']}",
            )

    def test_rule_packs(self) -> None:
        for case in self.corpus.get("rules") or []:
            hits = evaluate_rule_patches(
                case["files"],
                packs=case.get("packs"),
                overrides=case.get("overrides"),
            )
            self.assertEqual(
                sorted(hit["id"] for hit in hits),
                sorted(case["expect"]),
                case["name"],
            )
            if "expect_tier" in case:
                self.assertEqual(
                    escalate_tier("tier_0", hits),
                    case["expect_tier"],
                    case["name"],
                )

    def test_stats_golden(self) -> None:
        for case in self.corpus.get("stats") or []:
            decisions, outcomes = _stats_records(case)
            stats = compute_stats(decisions, outcomes, min_sample=int(case["min_sample"]))
            expect = case["expect"]
            self.assertAlmostEqual(stats["tier_0_precision"], expect["tier_0_precision"], places=4, msg=case["name"])
            self.assertEqual(stats["tier_0_merged"], expect["tier_0_merged"], case["name"])
            self.assertEqual(stats["tier_0_dirty"], expect["tier_0_dirty"], case["name"])
            self.assertAlmostEqual(
                stats["false_escalation_rate"], expect["false_escalation_rate"], places=4, msg=case["name"]
            )
            self.assertEqual(stats["roi"]["basis"], expect["roi_basis"], case["name"])
            self.assertEqual(stats["sample_sufficient"], expect["sample_sufficient"], case["name"])
            if "minutes_saved_per_pr" in expect:
                self.assertAlmostEqual(
                    stats["roi"]["minutes_saved_per_pr"], expect["minutes_saved_per_pr"], places=4, msg=case["name"]
                )

    def test_api_copy_in_sync(self) -> None:
        if not os.path.isfile(API_COPY):
            self.skipTest("tokensafe-api checkout is not a sibling directory")
        with open(FIXTURE, "r", encoding="utf-8") as fh:
            local = fh.read()
        with open(API_COPY, "r", encoding="utf-8") as fh:
            remote = fh.read()
        self.assertEqual(local, remote, "golden corpus drifted between engine and API repos")

        rules_local = os.path.join(os.path.dirname(__file__), "..", "tokensafe", "rules")
        rules_api = os.path.join(os.path.dirname(API_COPY), "rules")
        if os.path.isdir(rules_api):
            for name in sorted(os.listdir(rules_local)):
                if not name.endswith(".json"):
                    continue
                with open(os.path.join(rules_local, name), "r", encoding="utf-8") as fh:
                    engine_pack = fh.read()
                api_path = os.path.join(rules_api, name)
                self.assertTrue(os.path.isfile(api_path), f"rule pack {name} missing in API")
                with open(api_path, "r", encoding="utf-8") as fh:
                    self.assertEqual(engine_pack, fh.read(), f"rule pack {name} drifted")


if __name__ == "__main__":
    unittest.main()
