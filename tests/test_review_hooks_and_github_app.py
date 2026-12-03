import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tokensafe import adapter_core, review_github_app, review_policy
from tokensafe.review_brief import render_markdown
from tokensafe.review_gate import ReviewReport, VerificationEvidence
from tokensafe.review_router import RiskAssessment


def _generate_test_rsa_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def _make_dummy_report(tier: str = "tier_0", mode: str = "dry_run", gate_passed: bool = True, auto_merge: bool = False) -> ReviewReport:
    risk = RiskAssessment(
        tier=tier,
        score=10 if tier == "tier_0" else 75,
        diff_hash="deadbeef1234",
        base_ref="main",
        head_ref="feat/x",
        reasons=["Test reason"],
        escalated_by=[],
        files=[],
        hotspots=[],
        god_nodes_hit=[],
        routes_affected=[],
        blast_radius_files=[],
        contract_changes=[],
        critical_paths_hit=[],
        mechanical_summary={"tests": 1, "docs": 0, "assets": 0, "leaf_hunks": 0},
        orig_diff_tokens=100,
        sliced_diff="",
        sliced_diff_tokens=50,
    )
    return ReviewReport(
        allowed=True,
        tier=tier,
        mode=mode,
        auto_merge_eligible=auto_merge,
        gate_passed=gate_passed,
        assessment=risk,
        evidence=VerificationEvidence(),
        findings=[],
        critic_status="disabled",
    )


class TestReviewHooksAndGitHubApp(unittest.TestCase):
    def test_pre_pr_hook_dry_run_vs_enforce_and_loop_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "-C", tmp, "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", tmp, "config", "user.email", "dev@tokensafe.test"], check=True, capture_output=True)
            subprocess.run(["git", "-C", tmp, "config", "user.name", "Test"], check=True, capture_output=True)
            with open(os.path.join(tmp, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")
            subprocess.run(["git", "-C", tmp, "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", tmp, "commit", "-m", "init"], check=True, capture_output=True)

            # Broken syntax so the deterministic gate fails. Commit it: a push
            # gate reviews the commits being pushed, not the dirty working tree.
            with open(os.path.join(tmp, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("def broken(:\n    pass\n")
            subprocess.run(["git", "-C", tmp, "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", tmp, "commit", "-m", "broken"], check=True, capture_output=True)

            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})):
                # 1. Default dry_run never blocks git push
                res_dry = adapter_core.guard_pre_pr_command("git push origin feat", agent="cursor", cwd=tmp)
                self.assertIsNotNone(res_dry)
                self.assertEqual(res_dry["decision"], "allow")
                self.assertIn("Dry-Run", res_dry["reason"])

                # 2. Enforce mode blocks up to max_pre_review_loops, then asks
                review_policy.set_mode(tmp, "enforce")
                res1 = adapter_core.guard_pre_pr_command("git push origin feat", agent="cursor", cwd=tmp)
                self.assertEqual(res1["decision"], "deny")
                self.assertIn("Syntax check failed", res1["reason"])

                res2 = adapter_core.guard_pre_pr_command("gh pr create --fill", agent="claude_code", cwd=tmp)
                self.assertEqual(res2["decision"], "deny")

                res3 = adapter_core.guard_pre_pr_command("git push origin feat", agent="cursor", cwd=tmp)
                self.assertEqual(res3["decision"], "ask")
                self.assertIn("Auto-loop limit", res3["reason"])

    def test_github_app_jwt_and_hmac_verification(self):
        pem = _generate_test_rsa_pem()
        tok = review_github_app.create_app_jwt("12345", pem, now=1700000000)
        parts = tok.split(".")
        self.assertEqual(len(parts), 3)

        body = b'{"action":"opened"}'
        import hashlib
        import hmac

        sig = "sha256=" + hmac.new(b"topsecret", body, hashlib.sha256).hexdigest()
        self.assertTrue(review_github_app.verify_webhook_signature("topsecret", body, sig))
        self.assertFalse(review_github_app.verify_webhook_signature("topsecret", body, "sha256=bad"))

    def test_github_check_conclusions_and_publish(self):
        dry_chk = review_github_app.build_github_check_payload(_make_dummy_report("tier_2", "dry_run", True), "abc")
        self.assertEqual(dry_chk["conclusion"], "success")
        self.assertIn("[DRY-RUN]", dry_chk["output"]["title"])

        blk_chk = review_github_app.build_github_check_payload(_make_dummy_report("tier_2", "enforce", False), "abc")
        self.assertEqual(blk_chk["conclusion"], "action_required")

        t2_chk = review_github_app.build_github_check_payload(_make_dummy_report("tier_2", "enforce", True), "abc")
        self.assertEqual(t2_chk["conclusion"], "neutral")

        calls = []

        def fake_gh(method, url, token, body=None, **kwargs):
            calls.append((method, url, body))
            if method == "GET" and url.endswith("/comments?per_page=100"):
                return 200, []
            if method == "GET" and url.endswith("/labels"):
                return 200, []
            return 200, {"id": 42}

        with patch("tokensafe.review_github_app._gh_request", side_effect=fake_gh):
            report = _make_dummy_report("tier_0", "enforce", True, auto_merge=True)
            pub = review_github_app.publish_pr_review(
                owner="acme",
                repo="web",
                pr_number=7,
                head_sha="deadbeef",
                token="ghs_test",
                report=report,
                pr_node_id="PR_node_1",
            )
            self.assertTrue(pub["auto_merge"]["triggered"])
            self.assertEqual(pub["comment"]["action"], "created")
            self.assertEqual(pub["label"]["label"], "tokensafe:tier-0")
            self.assertTrue(any("/check-runs" in c[1] for c in calls))
            self.assertTrue(any("graphql" in c[1] for c in calls))

    def test_cloud_installation_link_and_unlink(self):
        class _FakeResp:
            def __init__(self, body):
                self._raw = json.dumps(body).encode("utf-8")
            def read(self):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        with (
            patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})),
            patch("tokensafe.license_manager.LicenseManager.get_active_license_key", return_value="TS2_TEAM_KEY"),
            patch("urllib.request.urlopen", return_value=_FakeResp({"success": True, "installation": {"installation_id": 777, "mode": "dry_run", "subscribed": True}})) as mock_open,
        ):
            res = review_github_app.link_cloud_installation(777, mode="enforce", auto_merge_tier0=True, semantic_critic=True)
            self.assertTrue(res["success"])
            req_obj = mock_open.call_args[0][0]
            self.assertTrue(req_obj.full_url.endswith("/api/team/github/link"))
            self.assertEqual(req_obj.get_method(), "POST")
            sent = json.loads(req_obj.data.decode("utf-8"))
            self.assertEqual(sent["installation_id"], 777)
            self.assertEqual(sent["mode"], "enforce")
            self.assertTrue(sent["auto_merge_tier0"])
            self.assertTrue(sent["semantic_critic_enabled"])

            ures = review_github_app.unlink_cloud_installation(777)
            self.assertTrue(ures["success"])
            ureq = mock_open.call_args[0][0]
            self.assertEqual(ureq.get_method(), "DELETE")
            self.assertIn("installation_id=777", ureq.full_url)


if __name__ == "__main__":
    unittest.main()
