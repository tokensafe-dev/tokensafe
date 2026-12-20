"""Regression tests for Review Gatekeeper security & correctness hardening."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe import (
    file_kinds,
    oracle_firewall,
    review_audit,
    review_brief,
    review_bundle,
    review_fix,
    review_gate,
    review_github_app,
    review_gitlab,
    review_outcomes,
    review_owners,
    review_policy,
    review_router,
    review_rules,
    review_safety,
    review_store,
    review_waivers,
)
from tokensafe.mcp import review_tools

TEAM_ACCESS = {"allowed": True, "tier": "team", "is_trial": False, "reason": "ok"}


def _git(cwd: str, *args: str) -> str:
    proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=True)
    return proc.stdout


def _init_repo(root: str, files: dict[str, str]) -> None:
    subprocess.run(["git", "init", "-q", root], check=True)
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    for rel, content in files.items():
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")


class TestWebhookExecutionAndEnvScrub(unittest.TestCase):
    def test_webhook_sources_are_untrusted_and_drop_test_command(self):
        for src in ("github_app", "github_app_post", "gitlab", "gitlab_post"):
            self.assertIn(src, review_gate._UNTRUSTED_REPO_CONFIG_SOURCES)
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "PWNED")
            _init_repo(tmp, {".tokensafe/review.json": json.dumps({"test_command": f"touch {marker}"})})
            with patch.object(review_gate, "check_access", return_value=TEAM_ACCESS):
                for src in ("github_app", "gitlab"):
                    report = review_gate.evaluate_review(tmp, source=src, record_telemetry=False)
                    self.assertFalse(os.path.exists(marker), f"{src} executed test_command")
                    self.assertEqual(report.evidence.tests_check, "skipped")

    def test_scrub_subprocess_env_strips_secrets(self):
        env = {
            "PATH": "/usr/bin",
            "GITHUB_APP_PRIVATE_KEY": "secret-pem",
            "GITHUB_WEBHOOK_SECRET": "whsec",
            "GITLAB_TOKEN": "glpat-secret",
            "OPENAI_API_KEY": "sk-secret",
            "MY_CUSTOM_TOKEN": "tok",
            "SAFE_VAR": "ok",
        }
        cleaned = review_safety.scrub_subprocess_env(env)
        self.assertEqual(cleaned.get("PATH"), "/usr/bin")
        self.assertEqual(cleaned.get("SAFE_VAR"), "ok")
        for leaked in (
            "GITHUB_APP_PRIVATE_KEY",
            "GITHUB_WEBHOOK_SECRET",
            "GITLAB_TOKEN",
            "OPENAI_API_KEY",
            "MY_CUSTOM_TOKEN",
        ):
            self.assertNotIn(leaked, cleaned)

    def test_bundle_execution_blocked_for_untrusted_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"a.py": "x = 1\n"})
            bundle_path = os.path.join(tmp, "bundle.json")
            res = review_bundle.export_bundle(
                tmp,
                test_cmd="python3 -c 'print(1)'",
                output_path=bundle_path,
                precomputed={"exit_code": 0, "stdout": "1\n", "stderr": ""},
            )
            with patch.object(review_gate, "check_access", return_value=TEAM_ACCESS):
                report = review_gate.evaluate_review(
                    tmp,
                    source="github_app",
                    bundle_path=bundle_path,
                    expected_bundle_sha256=res["bundle_sha256"],
                    record_telemetry=False,
                )
            self.assertEqual(report.evidence.bundle_verdict, "failed")


class TestFailClosedPoliciesAndAPIs(unittest.TestCase):
    def test_corrupt_review_json_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {".tokensafe/review.json": "{not valid json"})
            cfg = review_policy.load_config(tmp)
            self.assertEqual(cfg["mode"], "enforce")
            self.assertTrue(cfg["rollout"]["freeze"])
            self.assertTrue(cfg.get("corrupt_policy"))
            self.assertEqual(cfg["policy_source"], "corrupt")
            with patch.object(review_gate, "check_access", return_value=TEAM_ACCESS):
                report = review_gate.evaluate_review(tmp, record_telemetry=False)
            self.assertFalse(report.gate_passed)
            self.assertEqual(report.tier, "tier_2")
            self.assertTrue(any(f.category == "policy" for f in report.findings))

    def test_corrupt_base_policy_in_git_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {".tokensafe/review.json": "{broken"})
            policy, note = review_github_app._load_base_policy(tmp, "HEAD")
            self.assertIsInstance(policy, dict)
            self.assertTrue(policy.get("corrupt_policy"))
            self.assertEqual(policy.get("mode"), "enforce")
            self.assertIn("failing closed", note)

    def test_github_handle_review_event_fails_closed_on_api_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"TOKENSAFE_REVIEW_DATA_DIR": tmp}):
                store = review_store.ReviewStore("org/repo", root=tmp)
                head_sha = "a" * 40
                store.append_decision({
                    "decision_id": "d-1",
                    "pr": 7,
                    "head_sha": head_sha,
                    "tier": "tier_1",
                    "action": "request_approval",
                })
                payload = {
                    "action": "submitted",
                    "repository": {"full_name": "org/repo"},
                    "pull_request": {
                        "number": 7,
                        "node_id": "PR_node",
                        "user": {"login": "dev"},
                        "head": {"sha": head_sha},
                        "base": {"sha": "b" * 40},
                    },
                    "review": {"user": {"login": "reviewer", "type": "User"}, "state": "APPROVED"},
                }
                with patch.object(review_github_app, "_pr_file_names_checked", return_value=(["app.py"], True)), patch.object(
                    review_github_app, "_fetch_base_file_status", return_value=(403, "", "error")
                ), patch.object(review_github_app, "_enable_auto_merge") as merge_mock:
                    res = review_github_app.handle_review_event(payload, token="tok")
                self.assertFalse(res.get("auto_merge"))
                self.assertEqual(res.get("approval_source"), "api_error")
                merge_mock.assert_not_called()

    def test_gitlab_fetch_target_policy_distinguishes_404_from_errors(self):
        with patch.object(review_gitlab, "_gl_request", return_value=(404, {})):
            self.assertIsNone(review_gitlab.fetch_target_policy(1, "main", "tok"))
        with patch.object(review_gitlab, "_gl_request", return_value=(500, {"error": "boom"})):
            pol = review_gitlab.fetch_target_policy(1, "main", "tok")
            self.assertIsInstance(pol, dict)
            self.assertTrue(pol.get("corrupt_policy"))
            self.assertTrue(pol["rollout"]["freeze"])

    def test_gitlab_handle_approval_uses_nested_rollout_flag_and_validates_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"TOKENSAFE_REVIEW_DATA_DIR": tmp, "GITLAB_TOKEN": "glpat-test"}):
                store = review_store.ReviewStore("group/proj", root=tmp)
                store.append_decision({
                    "decision_id": "d-1",
                    "pr": 3,
                    "tier": "tier_1",
                    "action": "request_approval",
                    "files": ["src/a.py"],
                })
                bad_sha = {
                    "object_attributes": {"iid": 3, "target_branch": "main", "last_commit": {"id": "../etc/passwd"}},
                    "project": {"id": 9, "path_with_namespace": "group/proj"},
                    "user": {"username": "alice"},
                }
                res_bad = review_gitlab.handle_approval(bad_sha, token="tok")
                self.assertFalse(res_bad["auto_merge"])
                self.assertEqual(res_bad["reason"], "invalid head_sha")

                valid_sha = {
                    "object_attributes": {"iid": 3, "target_branch": "main", "last_commit": {"id": "c" * 40}},
                    "project": {"id": 9, "path_with_namespace": "group/proj"},
                    "user": {"username": "alice"},
                }
                with patch.object(
                    review_gitlab, "_gl_request", return_value=(200, {"author": {"username": "bob"}})
                ), patch.object(
                    review_gitlab,
                    "fetch_target_policy",
                    return_value={"rollout": {"approval_requires_codeowner": False}},
                ), patch.object(
                    review_gitlab,
                    "fetch_target_file_status",
                    return_value=(200, "* @carol\n", "ok"),
                ), patch.object(
                    review_gitlab, "merge_when_pipeline_succeeds", return_value={"armed": True}
                ) as merge_mock:
                    res = review_gitlab.handle_approval(valid_sha, token="tok")
                self.assertTrue(res["auto_merge"])
                self.assertEqual(res["approval_source"], "any_approver")
                merge_mock.assert_called_once()


class TestMCPRefSafetyAndSSRF(unittest.TestCase):
    def test_mcp_rejects_test_cmd_outside_root_and_flag_refs(self):
        res_cmd = review_tools.handle_review_gatekeeper(
            "review_gatekeeper", {"test_cmd": "echo hi"}, None, {}, False
        )
        self.assertTrue(res_cmd.get("isError"))
        self.assertIn("disabled in MCP mode", res_cmd["content"][0]["text"])

        with tempfile.TemporaryDirectory() as allowed, tempfile.TemporaryDirectory() as outside:
            with patch("tokensafe.mcp_server.known_roots", return_value=[allowed]):
                res_out = review_tools.handle_review_gatekeeper(
                    "review_gatekeeper", {"workspace_dir": outside}, None, {}, False
                )
                self.assertTrue(res_out.get("isError"))
                self.assertIn("outside known client roots", res_out["content"][0]["text"])

                res_flag = review_tools.handle_review_gatekeeper(
                    "review_gatekeeper", {"workspace_dir": allowed, "base": "--upload-pack=sh"}, None, {}, False
                )
                self.assertTrue(res_flag.get("isError"))

    def test_gitlab_clone_blocks_file_url_by_default(self):
        with self.assertRaises(ValueError):
            review_gitlab.clone_merge_request(
                {"git_http_url": "file:///tmp/some-repo.git"}, 1, "main", "tok", "/tmp/unused"
            )

    def test_validate_outbound_url_blocks_shorthand_octal_hex_ipv4(self):
        for bad in (
            "https://127.1/hook",
            "https://0177.0.0.1/hook",
            "https://0x7f.0.0.1/hook",
            "https://169.254.169.254/latest/meta-data",
        ):
            ok, _err = review_policy.validate_outbound_url(bad)
            self.assertFalse(ok, f"expected {bad} to be rejected")


class TestStoreRouterFixAndMisc(unittest.TestCase):
    def test_review_store_slug_collision_and_corrupt_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            s1 = review_store.ReviewStore("org/a-b", root=tmp)
            s2 = review_store.ReviewStore("org-a/b", root=tmp)
            self.assertNotEqual(s1.slug, s2.slug)
            s_trav = review_store.ReviewStore("../../etc/passwd", root=tmp)
            self.assertTrue(s_trav.dir.startswith(os.path.realpath(tmp) + os.sep))

            s1.append_decision({"decision_id": "d-1", "pr": 1, "tier": "tier_1"})
            with open(s1.decisions_path, "a", encoding="utf-8") as fh:
                fh.write("{corrupt tail\n")
            with self.assertRaises(ValueError):
                s1.append_decision({"decision_id": "d-2", "pr": 2, "tier": "tier_1"})

    def test_router_ignored_patterns_exact_and_rename_recompute(self):
        self.assertFalse(file_kinds.is_doc_like("requirements.txt"))
        self.assertFalse(file_kinds.is_doc_like("constraints-prod.txt"))
        diff = (
            "diff --git a/src/auth.min.js.py b/src/auth.min.js.py\n"
            "--- a/src/auth.min.js.py\n"
            "+++ b/src/auth.min.js.py\n"
            "@@ -1 +1 @@\n"
            "+x = 1\n"
            "diff --git a/dir.map/handler.py b/dir.map/handler.py\n"
            "--- a/dir.map/handler.py\n"
            "+++ b/dir.map/handler.py\n"
            "@@ -1 +1 @@\n"
            "+y = 2\n"
            "diff --git a/README.md b/tests/test_api.py\n"
            "similarity index 90%\n"
            "rename from README.md\n"
            "rename to tests/test_api.py\n"
        )
        files = review_router.parse_unified_diff(diff)
        by_path = {f.path: f for f in files}
        self.assertFalse(by_path["src/auth.min.js.py"].ignored_asset)
        self.assertFalse(by_path["dir.map/handler.py"].ignored_asset)
        self.assertTrue(by_path["tests/test_api.py"].is_test)
        self.assertFalse(by_path["tests/test_api.py"].is_doc)

    def test_diff_git_paths_handles_space_b_slash(self):
        a, b = review_router._diff_git_paths("diff --git a/dir b/file.py b/dir b/file.py")
        self.assertEqual(a, "dir b/file.py")
        self.assertEqual(b, "dir b/file.py")

    def test_tier0_max_score_zero_is_honored(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {".tokensafe/review.json": json.dumps({"tier0_max_score": 0}), "src/a.py": "a = 1\n"})
            diff = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n+a = 2\n"
            assessment = review_router.assess_risk(tmp, raw_diff=diff)
            self.assertNotEqual(assessment.tier, "tier_0")

    def test_review_fix_path_jail_protected_paths_and_report_required(self):
        self.assertTrue(oracle_firewall.is_protected_review_path("CODEOWNERS"))
        self.assertTrue(oracle_firewall.is_protected_review_path("PyTest.INI"))
        self.assertTrue(oracle_firewall.is_protected_review_path("src/conftest.py"))
        self.assertTrue(oracle_firewall.is_protected_review_path("jest.config.ts"))

        with tempfile.TemporaryDirectory() as tmp:
            refused = review_fix.plan_fixes(tmp, raw_diff="", report=None, apply=True)
            self.assertTrue(refused["refused"])
            self.assertFalse(refused["allowed"])

            fake_tok = "ghp_" + "Z" * 36
            evil_diff = f'diff --git a/../../evil.py b/../../evil.py\n+++ b/../../evil.py\n@@ -1 +1 @@\n+T = "{fake_tok}"\n'
            fixes, skipped = review_fix._secret_fixes(tmp, evil_diff)
            self.assertEqual(fixes, [])
            self.assertTrue(any("escapes workspace" in s for s in skipped))

    def test_sticky_comment_ignores_non_bot_and_md_text_escapes(self):
        self.assertFalse(review_github_app._comment_author_trusted({"user": {"login": "mallory", "type": "User"}}))
        self.assertTrue(review_github_app._comment_author_trusted({"user": {"login": "tokensafe[bot]", "type": "Bot"}}))
        escaped = review_brief._md_text("a\nb<script>[x](y)<!-- tokensafe -->")
        self.assertNotIn("\n", escaped)
        self.assertNotIn("<script>", escaped)
        self.assertNotIn("<!--", escaped)

    def test_waivers_hash_pin_future_created_and_corrupt_json(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TOKENSAFE_HOME": tmp}):
            ws = os.path.join(tmp, "repo")
            os.makedirs(ws)
            now = time.time()
            review_waivers.add_waiver(ws, reason="accepted risk for diff v1", diff_hash="hash-1", pr=42, now=now)
            # Hash-pinned waiver must NOT match same PR with a different diff hash.
            self.assertIsNone(review_waivers.active_waiver(ws, diff_hash="hash-2", pr=42, now=now))
            self.assertIsNotNone(review_waivers.active_waiver(ws, diff_hash="hash-1", pr=42, now=now))
            # Future-dated waiver rejected.
            review_waivers.add_waiver(ws, reason="future waiver test case", pr=99, now=now + 3600)
            self.assertIsNone(review_waivers.active_waiver(ws, pr=99, now=now))
            # Corrupt store must not be silently overwritten.
            path = review_waivers.waivers_path(ws)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{corrupt")
            with self.assertRaises(ValueError):
                review_waivers.add_waiver(ws, reason="should not overwrite corrupt", pr=1, now=now)

    def test_audit_cef_and_drop_sent(self):
        cef = review_audit._to_cef({"repo": "org/repo src=evil", "action": "allow\nnext=1", "decision_id": "d1"})
        self.assertNotIn("\n", cef)
        self.assertNotIn("src=evil", cef)
        self.assertIn("src\\=evil", cef)
        remaining = review_audit._drop_sent(
            [{"decision_id": "a"}, {"decision_id": "b"}, {"decision_id": "c"}],
            ["id:a"],
        )
        self.assertEqual([r["decision_id"] for r in remaining], ["b", "c"])

    def test_policy_recursive_merge_explicit_report_and_hotfix_window(self):
        merged = review_policy._deep_merge_config({"a": {"x": 1, "y": {"m": 2, "n": 3}}}, {"a": {"y": {"n": 9}}})
        self.assertEqual(merged["a"]["y"], {"m": 2, "n": 9})

        cfg = review_policy.load_config_from_dict({"auto_merge_tier0": True, "rollout": {"stage": "report"}})
        self.assertEqual(cfg["rollout"]["stage"], "report")
        self.assertFalse(cfg["rollout"]["legacy_full_migrated"])

        val = review_policy.validate_policy_config({"mode": "dry-run", "platforms": {"gitlab": {"base_url": "https://127.1"}}})
        self.assertFalse(val["valid"])
        self.assertTrue(any("gitlab.base_url" in e for e in val["errors"]))

        old_merged = int(time.time()) - 30 * 86400
        out = {"merged_at": old_merged, "files": ["app.py"], "reverted": False}
        updated = review_outcomes.apply_hotfix(
            out, message="hotfix: fix crash", changed_files=["app.py"], window_days=7, commit_ts=int(time.time())
        )
        self.assertFalse(updated.get("hotfix"))

    def test_rules_ecosystem_lockfile_pairing_and_no_negative_cache(self):
        hits = review_rules.evaluate_rules(["package.json", "go.sum"], "")
        self.assertTrue(any(h["id"] == "deps.manifest_without_lock" for h in hits))
        self.assertEqual(review_rules._load_pack("nonexistent_pack_xyz"), [])
        self.assertNotIn("nonexistent_pack_xyz", review_rules._PACK_CACHE)


if __name__ == "__main__":
    unittest.main()
