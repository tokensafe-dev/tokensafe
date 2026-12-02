import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import review_policy


class TestReviewPolicy(unittest.TestCase):
    def test_tier_gating_team_only(self):
        for denied_tier in ("guest", "free", "solo"):
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=(denied_tier, {})):
                res = review_policy.check_access()
                self.assertFalse(res["allowed"], f"Expected {denied_tier} to be denied")

        for allowed_tier in ("team", "enterprise"):
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=(allowed_tier, {})):
                res = review_policy.check_access()
                self.assertTrue(res["allowed"], f"Expected {allowed_tier} to be allowed")

    def test_team_trial_and_kill_switch(self):
        with patch(
            "tokensafe.license_manager.LicenseManager.get_active_license",
            return_value=("team", {"is_trial": True}),
        ):
            res = review_policy.check_access()
            self.assertTrue(res["allowed"])
            self.assertTrue(res["is_trial"])

        with patch.dict(os.environ, {"TOKENSAFE_REVIEW_DISABLED": "1"}):
            with patch(
                "tokensafe.license_manager.LicenseManager.get_active_license",
                return_value=("enterprise", {}),
            ):
                res = review_policy.check_access()
                self.assertFalse(res["allowed"])

    def test_default_dry_run_and_mode_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, cfg = review_policy.ensure_repo_config(tmp)
            self.assertTrue(os.path.isfile(path))
            self.assertEqual(cfg["mode"], "dry_run")
            self.assertFalse(cfg["auto_merge_tier0"])
            self.assertFalse(cfg["semantic_critic"]["enabled"])

            updated = review_policy.set_mode(tmp, "enforce", auto_merge_tier0=True)
            self.assertEqual(updated["mode"], "enforce")
            self.assertTrue(updated["auto_merge_tier0"])

            with self.assertRaises(ValueError):
                review_policy.set_mode(tmp, "invalid_mode")

    def test_roi_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            review_policy.record_review_run(
                tmp, tier="tier_0", score=10, mode="dry_run", diff_hash="aaa", gate_passed=True
            )
            review_policy.record_review_run(
                tmp, tier="tier_1", score=35, mode="dry_run", diff_hash="bbb", gate_passed=True
            )
            review_policy.record_review_run(
                tmp, tier="tier_2", score=80, mode="dry_run", diff_hash="ccc", gate_passed=True
            )
            roi = review_policy.summarize_roi(tmp)
            self.assertEqual(roi["total_runs"], 3)
            self.assertEqual(roi["tiers"], {"tier_0": 1, "tier_1": 1, "tier_2": 1})
            self.assertEqual(roi["estimated_minutes_saved"], 23)


if __name__ == "__main__":
    unittest.main()
