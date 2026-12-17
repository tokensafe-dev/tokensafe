"""Tests for the Review Gatekeeper what-if calibrate command."""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import tokensafe.review_contracts as review_contracts
from tokensafe.cli import main
from tokensafe.review_calibrate import simulate_sweep, simulate_threshold
from tokensafe.review_store import ReviewStore


def _decision(decision_id: str, tier: int, score: int, **extra) -> dict:
    record = {
        "decision_id": decision_id,
        "ts": 1,
        "repo": "acme/web",
        "pr": score,
        "base_sha": "a" * 40,
        "head_sha": "b" * 40,
        "diff_hash": "abc",
        "tier": f"tier_{tier}",
        "score": score,
        "stage": "full",
        "action": "enable_auto_merge",
        "mode": "enforce",
        "gate_passed": True,
        "policy_hash": "ph",
        "policy_source": "repo",
        "evaluator": "engine-graph",
        "signals": ["files", "graph"],
        "rules_fired": [],
        "findings": [],
        "critic_status": "disabled",
        "tests_check": "skipped",
        "ci_checks": "skipped",
        "actor": {"type": "cli", "id": ""},
        "merge_commit": "",
        "outcome_id": "",
    }
    record.update(extra)
    return record


def _outcome(decision_id: str, score: int, *, merged: bool = True, dirty: bool = False) -> dict:
    record = review_contracts.outcome_record(
        decision_id=decision_id, repo="acme/web", pr=score, tier="tier_0", evaluator="engine-graph"
    )
    record["state"] = "merged" if merged else "open"
    if dirty:
        record["reverted"] = True
        record["revert_ref"] = "sha"
    return record


def _run(argv: list) -> str:
    out = io.StringIO()
    with patch("sys.stdout", out):
        main(argv)
    return out.getvalue()


class TestCalibratePure(unittest.TestCase):
    def test_empty(self):
        result = simulate_threshold([], [], 20)
        self.assertEqual(result["total_decisions"], 0)
        self.assertEqual(result["simulated_tier0"], 0)
        self.assertEqual(result["pr_to_tier0_share"], 0.0)
        self.assertEqual(result["n_merged"], 0)
        self.assertEqual(result["dirty_share"], 0.0)

    def test_threshold_membership_and_dirty_share(self):
        decisions = [_decision("d1", 0, 2), _decision("d2", 0, 8), _decision("d3", 1, 15)]
        outcomes = [_outcome("d1", 2), _outcome("d2", 8, dirty=True)]
        low = simulate_threshold(decisions, outcomes, 5)
        high = simulate_threshold(decisions, outcomes, 10)
        self.assertEqual(low["simulated_tier0"], 1)
        self.assertEqual(low["n_merged"], 1)
        self.assertEqual(low["dirty"], 0)
        self.assertEqual(high["simulated_tier0"], 2)
        self.assertEqual(high["pr_to_tier0_share"], round(2 / 3, 4))
        self.assertEqual(high["n_merged"], 2)
        self.assertEqual(high["dirty"], 1)
        self.assertEqual(high["dirty_share"], 0.5)
        lo, hi = high["dirty_share_ci"]
        self.assertLess(lo, 0.5)
        self.assertGreater(hi, 0.5)
        self.assertEqual(high["baseline_tier0_share"], round(2 / 3, 4))
        self.assertEqual(high["baseline_dirty_share"], 0.5)
        self.assertFalse(high["sample_sufficient"])

    def test_gate_failure_and_hard_escalation_excluded(self):
        decisions = [
            _decision("d1", 0, 2),
            _decision("d2", 1, 3, gate_passed=False),
            _decision("d3", 2, 4, rules_fired=["critical_path"]),
        ]
        result = simulate_threshold(decisions, [], 10)
        self.assertEqual(result["simulated_tier0"], 1)

    def test_sweep_rows(self):
        rows = simulate_sweep(
            [_decision("d1", 0, 2)], [_outcome("d1", 2)], thresholds=[0, 10]
        )
        self.assertEqual([row["threshold"] for row in rows], [0, 10])
        self.assertEqual(rows[0]["simulated_tier0"], 0)
        self.assertEqual(rows[1]["simulated_tier0"], 1)


class TestCalibrateCLI(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tsreview_")
        self.addCleanup(shutil.rmtree, self.root, True)
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_REVIEW_DATA_DIR": self.root,
                "TOKENSAFE_REVIEW_REPO": "acme/web",
            },
            clear=False,
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def _seed(self):
        store = ReviewStore("acme/web")
        store.append_decision(_decision("d1", 0, 2))
        store.append_decision(_decision("d2", 1, 15))
        store.upsert_outcome(_outcome("d1", 2))
        store.upsert_outcome(_outcome("d2", 15, dirty=True))

    def test_json_single_threshold(self):
        self._seed()
        with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})):
            output = _run(
                [
                    "review",
                    "calibrate",
                    "--project",
                    self.root,
                    "--threshold",
                    "10",
                    "--json",
                ]
            )
        payload = json.loads(output)
        self.assertEqual(payload["repo"], "acme/web")
        self.assertTrue(payload["read_only"])
        self.assertEqual(payload["mode"], "single")
        self.assertEqual(payload["threshold"], 10)
        self.assertEqual(payload["simulated_tier0"], 1)
        self.assertEqual(payload["total_decisions"], 2)

    def test_json_sweep(self):
        self._seed()
        output = _run(
            [
                "review",
                "calibrate",
                "--project",
                self.root,
                "--sweep",
                "5",
                "--json",
            ]
        )
        payload = json.loads(output)
        self.assertEqual(payload["mode"], "sweep")
        self.assertTrue(payload["rows"])
        self.assertIn("dirty_share_ci", payload["rows"][0])

    def test_text_output(self):
        self._seed()
        output = _run(["review", "calibrate", "--project", self.root, "--repo", "acme/web"])
        self.assertIn("What-If calibration", output)
        self.assertIn("baseline:", output)


if __name__ == "__main__":
    unittest.main()
