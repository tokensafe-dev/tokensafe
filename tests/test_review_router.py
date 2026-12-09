import os
import subprocess
import tempfile
import unittest

from tokensafe.review_router import assess_risk


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", repo, *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


class TestReviewRouter(unittest.TestCase):
    def _make_sample_repo(self, tmp: str) -> str:
        _git(tmp, "init", "-b", "main")
        _git(tmp, "config", "user.email", "dev@tokensafe.test")
        _git(tmp, "config", "user.name", "TokenSafe Test")

        os.makedirs(os.path.join(tmp, "app", "auth"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "tests"), exist_ok=True)

        # God Node core.py imported by 6 modules
        with open(os.path.join(tmp, "app", "core.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "def compute_total(amount: int) -> int:\n"
                "    return amount + 1\n"
            )
        for idx in range(6):
            with open(os.path.join(tmp, "app", f"consumer_{idx}.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "from app.core import compute_total\n"
                    f"def run_{idx}():\n"
                    f"    return compute_total({idx})\n"
                )

        # Leaf helper with 0 importers
        with open(os.path.join(tmp, "app", "leaf_helper.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "def format_label(name: str) -> str:\n"
                "    return name.strip()\n"
            )

        # Critical auth module
        with open(os.path.join(tmp, "app", "auth", "login.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "def verify_session(token: str) -> bool:\n"
                "    return bool(token)\n"
            )

        with open(os.path.join(tmp, "tests", "test_leaf.py"), "w", encoding="utf-8") as fh:
            fh.write("def test_ok():\n    assert True\n")

        with open(os.path.join(tmp, "pytest.ini"), "w", encoding="utf-8") as fh:
            fh.write("[pytest]\naddopts = -q\n")

        _git(tmp, "add", ".")
        _git(tmp, "commit", "-m", "init")
        return tmp

    def test_leaf_and_test_change_routes_tier1(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_sample_repo(tmp)
            with open(os.path.join(tmp, "app", "leaf_helper.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "def format_label(name: str) -> str:\n"
                    "    return name.strip().lower()\n"
                )
            with open(os.path.join(tmp, "tests", "test_leaf.py"), "w", encoding="utf-8") as fh:
                fh.write("def test_ok():\n    assert 'a' == 'a'\n")

            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_1")
            self.assertEqual(res.god_nodes_hit, [])
            self.assertGreaterEqual(res.mechanical_summary["tests"], 1)
            self.assertIn("Test files changed", " ".join(res.reasons))
            self.assertIn("Test integrity", " ".join(res.reasons))

    def test_added_skip_marker_routes_tier1(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_sample_repo(tmp)
            with open(os.path.join(tmp, "tests", "test_leaf.py"), "w", encoding="utf-8") as fh:
                fh.write("import pytest\n\n@pytest.mark.skip\ndef test_ok():\n    assert True\n")

            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_1")
            self.assertIn("skip/only", " ".join(res.reasons))

    def test_test_config_change_escalates_tier2(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_sample_repo(tmp)
            with open(os.path.join(tmp, "pytest.ini"), "w", encoding="utf-8") as fh:
                fh.write("[pytest]\naddopts = -q -k 'not slow'\n")

            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_2")
            self.assertIn("test_config_change", res.escalated_by)

    def test_god_node_body_edit_routes_tier1(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_sample_repo(tmp)
            with open(os.path.join(tmp, "app", "core.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "def compute_total(amount: int) -> int:\n"
                    "    return amount + 2\n"
                )
            res = assess_risk(tmp)
            self.assertIn(res.tier, ("tier_1", "tier_2"))
            self.assertTrue(len(res.god_nodes_hit) >= 1)
            self.assertTrue(len(res.hotspots) >= 1)
            self.assertEqual(res.hotspots[0].symbols[0]["name"], "compute_total")

    def test_god_node_contract_change_escalates_tier2(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_sample_repo(tmp)
            with open(os.path.join(tmp, "app", "core.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "def compute_total(amount: int, tax: int = 0) -> int:\n"
                    "    return amount + tax\n"
                )
            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_2")
            self.assertTrue(len(res.contract_changes) >= 1)

    def test_mobile_iap_critical_paths_escalate_tier2(self):
        for rel in (
            "app/ios/StoreKitManager.swift",
            "app/ios/SubscriptionStore.swift",
            "app/android/IapBilling.kt",
        ):
            with tempfile.TemporaryDirectory() as tmp:
                self._make_sample_repo(tmp)
                path = os.path.join(tmp, *rel.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("// in-app purchase handling\n")
                _git(tmp, "add", rel)
                res = assess_risk(tmp)
                self.assertEqual(res.tier, "tier_2", rel)
                self.assertIn("critical_path_touched", res.escalated_by, rel)

    def test_critical_path_escalates_tier2(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_sample_repo(tmp)
            with open(os.path.join(tmp, "app", "auth", "login.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "def verify_session(token: str) -> bool:\n"
                    "    return len(token) > 4\n"
                )
            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_2")
            self.assertIn("critical_path_touched", res.escalated_by)


if __name__ == "__main__":
    unittest.main()
