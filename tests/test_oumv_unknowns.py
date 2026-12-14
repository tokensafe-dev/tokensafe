"""Tests for structured `unknowns` in OUMV brief/offline verify and Review Gatekeeper."""

import os
import tempfile
import unittest

from tokensafe.oumv_brief import build_brief
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe.review_brief import render_markdown, render_terminal
from tokensafe.review_gate import (
    RiskAssessment,
    ReviewReport,
    VerificationEvidence,
    _populate_evidence_unknowns,
)


class TestOumvAndReviewUnknowns(unittest.TestCase):
    def test_oumv_brief_reports_dynamic_and_untyped_unknowns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "dyn.py")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(
                    "from typing import Any\n\n"
                    "def dispatch(obj: Any, name: str):\n"
                    "    return getattr(obj, name)()\n"
                )
            brief = build_brief(tmp, "dyn.py")
            self.assertTrue(brief.get("targetResolved"))
            areas = {u["area"] for u in brief.get("unknowns") or []}
            self.assertIn("dynamic_dispatch", areas)
            self.assertIn("return_types", areas)
            self.assertIn("type_erasure", areas)

    def test_oumv_static_verify_includes_unknowns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = OUMVGateway._static_verify("missing_route", "invoke", {}, tmp, None)
            self.assertEqual(res["status"], "UNKNOWN")
            areas = {u["area"] for u in res.get("unknowns") or []}
            self.assertIn("static_target_missing", areas)
            self.assertIn("runtime_execution", areas)

    def test_review_evidence_unknowns_rendered_in_briefs(self) -> None:
        ev = VerificationEvidence(tests_check="skipped", ci_checks="skipped", syntax_check="passed")
        _populate_evidence_unknowns(ev, critic_status="disabled", dropped_repo_test_cmd=True)
        areas = {u["area"] for u in ev.unknowns}
        self.assertEqual(areas, {"tests", "ci", "semantic_review"})

        assessment = RiskAssessment(
            tier="tier_1",
            score=20,
            diff_hash="abc123",
            base_ref="main",
            head_ref="feat",
            reasons=[],
            escalated_by=[],
            files=[],
            hotspots=[],
            god_nodes_hit=[],
            routes_affected=[],
            blast_radius_files=[],
            contract_changes=[],
            critical_paths_hit=[],
            mechanical_summary={"tests": 0, "docs": 0, "assets": 0, "leaf_hunks": 0},
            orig_diff_tokens=10,
            sliced_diff="",
            sliced_diff_tokens=10,
        )
        report = ReviewReport(
            allowed=True,
            tier="tier_1",
            mode="dry_run",
            auto_merge_eligible=False,
            gate_passed=True,
            assessment=assessment,
            evidence=ev,
            findings=[],
            critic_status="disabled",
        )
        md = render_markdown(report)
        term = render_terminal(report)
        self.assertIn("Unverified / Unknowns", md)
        self.assertIn("Unknowns:", term)


if __name__ == "__main__":
    unittest.main()
