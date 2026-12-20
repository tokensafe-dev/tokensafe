"""Calibration, rollout, audit and ownership regressions for the Review Gatekeeper."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe import review_contracts, review_outcomes, review_owners, review_policy, review_waivers
from tokensafe.review_gate import evaluate_review
from tokensafe.review_store import ReviewStore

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


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tsreview_")
        self.addCleanup(__import__("shutil").rmtree, self.root, True)
        self._env = patch.dict(os.environ, {"TOKENSAFE_REVIEW_DATA_DIR": self.root}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)


class TestDecisionStore(_StoreCase):
    def _record(self, decision_id="d1", tier="tier_0"):
        return {
            "decision_id": decision_id,
            "ts": 1,
            "repo": "acme/web",
            "pr": 7,
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "diff_hash": "abc",
            "tier": tier,
            "score": 5,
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

    def test_chain_append_verify_and_tamper(self):
        store = ReviewStore("acme/web")
        first = store.append_decision(self._record("d1"))
        second = store.append_decision(self._record("d2"))
        self.assertEqual(second["prev_hash"], first["entry_hash"])
        self.assertEqual(store.verify(), [])
        self.assertEqual(len(store.decisions()), 2)
        # Tampering with the NDJSON is detected.
        path = store.decisions_path
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
        tampered = json.loads(lines[0])
        tampered["tier"] = "tier_1"
        lines[0] = json.dumps(tampered, sort_keys=True) + "\n"
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
        self.assertTrue(store.verify())

    def test_append_is_idempotent(self):
        store = ReviewStore("acme/web")
        store.append_decision(self._record("d1"))
        store.append_decision(self._record("d1"))
        self.assertEqual(len(store.decisions()), 1)

    def test_find_decision_by_pr_and_head(self):
        store = ReviewStore("acme/web")
        store.append_decision(self._record("d1"))
        self.assertEqual(store.find_decision(7)["decision_id"], "d1")
        self.assertEqual(store.find_decision(7, "b" * 40)["decision_id"], "d1")
        self.assertEqual(store.find_decision(7, "c" * 40), {})

    def test_outcome_upsert_and_summary(self):
        store = ReviewStore("acme/web")
        store.append_decision(self._record("d1"))
        record = review_contracts.outcome_record(
            decision_id="d1", repo="acme/web", pr=7, tier="tier_0", evaluator="engine-graph"
        )
        store.upsert_outcome(record)
        updated = dict(record, reverted=True, revert_ref="sha")
        store.upsert_outcome(updated)
        self.assertTrue(store.get_outcome("d1")["reverted"])
        summary = store.summary()
        self.assertEqual(summary["merged"], 1)
        self.assertEqual(summary["dirty_merges"], 1)


class TestOutcomeClassification(unittest.TestCase):
    def test_revert_requires_reference(self):
        outcome = {"pr": 7, "merge_commit": "abcdef1234"}
        matched = review_outcomes.apply_revert(
            outcome, message='Revert "Add feature"', body="This reverts #7."
        )
        self.assertTrue(matched.get("reverted"))
        unrelated = review_outcomes.apply_revert(outcome, message="Revert something", body="")
        self.assertFalse(unrelated.get("reverted"))

    def test_hotfix_requires_overlap_and_message(self):
        outcome = {"pr": 7, "files": ["app/core.py"], "reverted": False}
        fixed = review_outcomes.apply_hotfix(
            outcome, message="hotfix: guard null", changed_files=["app/core.py"]
        )
        self.assertTrue(fixed.get("hotfix"))
        other = review_outcomes.apply_hotfix(
            outcome, message="hotfix: guard null", changed_files=["docs/readme.md"]
        )
        self.assertFalse(other.get("hotfix"))
        normal = review_outcomes.apply_hotfix(
            outcome, message="feat: more", changed_files=["app/core.py"]
        )
        self.assertFalse(normal.get("hotfix"))

    def test_incident_labels(self):
        outcome = {}
        hit = review_outcomes.apply_incident(
            outcome, labels=["SEV1"], configured_labels=["incident", "sev1"]
        )
        self.assertTrue(hit.get("incident"))
        miss = review_outcomes.apply_incident(
            outcome, labels=["enhancement"], configured_labels=["incident"]
        )
        self.assertFalse(miss.get("incident"))

    def test_review_event_tracks_first_review_and_changes(self):
        outcome = {}
        first = review_outcomes.apply_review_event(
            outcome, submitted_at=100, state="APPROVED", comment_count=2
        )
        self.assertEqual(first["first_review_at"], 100)
        self.assertEqual(first["review_comments"], 2)
        changes = review_outcomes.apply_review_event(
            first, submitted_at=200, state="CHANGES_REQUESTED", comment_count=3
        )
        self.assertEqual(changes["first_review_at"], 100)
        self.assertTrue(changes["returned"])
        self.assertEqual(changes["changes_requested"], 1)
        bot = review_outcomes.apply_review_event(
            first, submitted_at=300, state="CHANGES_REQUESTED", is_bot=True
        )
        self.assertFalse(bot.get("returned"))


class TestCalibrationStats(unittest.TestCase):
    def _decision(self, idx, tier):
        return {"decision_id": f"d{idx}", "tier": tier, "repo": "acme/web", "pr": idx}

    def _merged(self, idx, tier, **extra):
        base = {
            "decision_id": f"d{idx}",
            "tier": tier,
            "state": "merged",
            "time_to_merge_seconds": 600,
            "review_comments": 4,
            "changes_requested": 1,
        }
        base.update(extra)
        return base

    def test_precision_false_escalation_and_ci(self):
        decisions = [self._decision(i, "tier_0") for i in range(10)] + [
            self._decision(i, "tier_1") for i in range(10, 16)
        ]
        outcomes = [self._merged(i, "tier_0") for i in range(9)] + [
            self._merged(9, "tier_0", reverted=True)
        ]
        outcomes += [self._merged(i, "tier_1", review_comments=0, changes_requested=0) for i in range(10, 16)]
        stats = review_outcomes.compute_stats(decisions, outcomes, min_sample=10)
        self.assertAlmostEqual(stats["tier_0_precision"], 0.9, places=4)
        lo, hi = stats["tier_0_precision_ci"]
        self.assertTrue(0.5 <= lo < 0.9 < hi <= 1.0)
        self.assertEqual(stats["false_escalation_rate"], 1.0)
        self.assertEqual(stats["roi"]["basis"], "estimated")

    def test_measured_roi_requires_sample(self):
        decisions = [self._decision(i, "tier_0") for i in range(30)] + [
            self._decision(i, "tier_1") for i in range(30, 60)
        ]
        outcomes = [self._merged(i, "tier_0", time_to_merge_seconds=300) for i in range(30)]
        outcomes += [self._merged(i, "tier_1", time_to_merge_seconds=1200) for i in range(30, 60)]
        stats = review_outcomes.compute_stats(decisions, outcomes, min_sample=30)
        self.assertEqual(stats["roi"]["basis"], "measured")
        self.assertAlmostEqual(stats["roi"]["minutes_saved_per_pr"], 15.0, places=1)
        self.assertTrue(stats["sample_sufficient"])


class TestWaivers(unittest.TestCase):
    def test_waiver_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                review_waivers.add_waiver(tmp, reason="short", diff_hash="h")
            waiver = review_waivers.add_waiver(tmp, reason="known flaky test", diff_hash="h", now=1000)
            self.assertIsNotNone(review_waivers.active_waiver(tmp, diff_hash="h", now=1001))
            self.assertIsNone(review_waivers.active_waiver(tmp, diff_hash="h", now=waiver["expires_at"] + 1))
            self.assertTrue(review_waivers.revoke_waiver(tmp, waiver["id"]))
            self.assertIsNone(review_waivers.active_waiver(tmp, diff_hash="h", now=1001))

    def test_security_blockers_are_not_waivable(self):
        from tokensafe.review_gate import ReviewFinding

        security = [ReviewFinding("a.py", "f", 1, "blocker", "secret", "token", "")]
        tests = [ReviewFinding("a.py", "f", 1, "blocker", "tests", "red", "")]
        self.assertTrue(review_waivers.security_blocked(security))
        self.assertFalse(review_waivers.security_blocked(tests))


class TestRolloutAndApproval(unittest.TestCase):
    def _repo(self, tmp):
        _init(tmp, {"README.md": "# readme\n"})
        with open(os.path.join(tmp, "README.md"), "a", encoding="utf-8") as fh:
            fh.write("\nmore docs\n")

    def test_stage_actions_and_freeze(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                report = evaluate_review(
                    tmp,
                    config_override={"mode": "enforce", "rollout": {"stage": "report"}},
                    record_telemetry=False,
                )
                self.assertEqual(report.action, "label")
                self.assertFalse(report.auto_merge_eligible)
                approval = evaluate_review(
                    tmp,
                    config_override={"mode": "enforce", "rollout": {"stage": "approval"}},
                    record_telemetry=False,
                )
                self.assertEqual(approval.action, "request_approval")
                full = evaluate_review(
                    tmp,
                    config_override={"mode": "enforce", "rollout": {"stage": "full"}},
                    record_telemetry=False,
                )
                self.assertEqual(full.action, "enable_auto_merge")
                frozen = evaluate_review(
                    tmp,
                    config_override={
                        "mode": "enforce",
                        "rollout": {"stage": "full", "freeze": True, "freeze_reason": "incident"},
                    },
                    record_telemetry=False,
                )
                self.assertEqual(frozen.action, "none")

    def test_legacy_auto_merge_migrates_to_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {".tokensafe/review.json": '{"mode": "enforce", "auto_merge_tier0": true}\n'})
            cfg = review_policy.load_config(tmp)
            self.assertEqual(cfg["rollout"]["stage"], "full")
            self.assertTrue(cfg["rollout"]["legacy_full_migrated"])

    def test_explicit_report_stage_stays_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(
                tmp,
                {
                    ".tokensafe/review.json": json.dumps(
                        {"mode": "enforce", "auto_merge_tier0": False, "rollout": {"stage": "report"}}
                    )
                },
            )
            self.assertEqual(review_policy.load_config(tmp)["rollout"]["stage"], "report")

    def test_explicit_demotion_clears_legacy_auto_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {".tokensafe/review.json": '{"mode": "enforce", "auto_merge_tier0": true}\n'})
            self.assertEqual(review_policy.load_config(tmp)["rollout"]["stage"], "full")
            cfg = review_policy.set_stage(tmp, "approval")
            self.assertEqual(cfg["rollout"]["stage"], "approval")
            self.assertFalse(cfg["auto_merge_tier0"])
            reloaded = review_policy.load_config(tmp)
            self.assertEqual(reloaded["rollout"]["stage"], "approval")
            self.assertFalse(reloaded["rollout"]["legacy_full_migrated"])

    def test_approver_policy(self):
        allowed, source = review_owners.approver_allowed(
            approver="alice", author="bob", owners={"alice", "org/team"}
        )
        self.assertTrue(allowed)
        self.assertEqual(source, "codeowner")
        denied, _ = review_owners.approver_allowed(
            approver="bob", author="bob", owners={"bob"}
        )
        self.assertFalse(denied)
        denied_bot, _ = review_owners.approver_allowed(
            approver="dependabot[bot]", author="bob", owners={"dependabot[bot]"}
        )
        self.assertFalse(denied_bot)
        any_ok, any_source = review_owners.approver_allowed(
            approver="carol", author="bob", owners=set()
        )
        self.assertTrue(any_ok)
        self.assertEqual(any_source, "any_approver")
        team_ok, _ = review_owners.approver_allowed(
            approver="dave", author="bob", owners={"@org/team"}, known_team_members={"dave"}
        )
        self.assertTrue(team_ok)


class TestCodeowners(unittest.TestCase):
    def test_last_match_wins_and_basename_patterns(self):
        entries = review_owners.parse_codeowners(
            "# comment\n* @default\n*.py @python\n/app/core.py @core\n"
        )
        owners = review_owners.codeowners_for(entries, ["app/core.py", "lib/util.py"])
        self.assertEqual(owners["app/core.py"], ["core"])
        self.assertEqual(owners["lib/util.py"], ["python"])

    def test_globstar_and_directory_patterns(self):
        entries = review_owners.parse_codeowners(
            "/src/** @src\n/docs/ @docs\npackage.json @release\n"
        )
        owners = review_owners.codeowners_for(
            entries, ["src/a/b.ts", "docs/guide.md", "nested/package.json"]
        )
        self.assertEqual(owners["src/a/b.ts"], ["src"])
        self.assertEqual(owners["docs/guide.md"], ["docs"])
        self.assertEqual(owners["nested/package.json"], ["release"])


class TestContracts(unittest.TestCase):
    def test_policy_hash_is_stable_and_ignores_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init(tmp, {"app.py": "x = 1\n"})
            cfg = review_policy.load_config(tmp)
            first = review_contracts.canonical_policy_hash(cfg)
            cfg["policy_source"] = "somewhere"
            self.assertEqual(first, review_contracts.canonical_policy_hash(cfg))
            cfg["mode"] = "enforce"
            self.assertNotEqual(first, review_contracts.canonical_policy_hash(cfg))

    def test_decision_validator(self):
        record = {
            "decision_id": "d1",
            "repo": "acme/web",
            "tier": "tier_0",
            "stage": "full",
            "action": "enable_auto_merge",
            "evaluator": "engine-graph",
            "signals": ["files"],
            "findings": [],
            "rules_fired": [],
            "schema_version": review_contracts.SCHEMA_VERSION,
        }
        self.assertEqual(review_contracts.decision_problems(record), [])
        self.assertTrue(review_contracts.decision_problems(dict(record, stage="bogus")))


class TestGitHubEventHandlers(_StoreCase):
    def _decision(self, store, pr=7, head="b" * 40, action="request_approval"):
        record = {
            "decision_id": "d1",
            "ts": int(time.time()),
            "repo": "acme/web",
            "pr": pr,
            "base_sha": "a" * 40,
            "head_sha": head,
            "diff_hash": "abc",
            "tier": "tier_0",
            "score": 5,
            "stage": "approval",
            "action": action,
            "mode": "enforce",
            "gate_passed": True,
            "policy_hash": "ph",
            "policy_source": "base",
            "evaluator": "cloud-files",
            "signals": ["files"],
            "rules_fired": [],
            "findings": [],
            "critic_status": "disabled",
            "tests_check": "skipped",
            "ci_checks": "skipped",
            "actor": {"type": "github_app", "id": ""},
            "merge_commit": "",
            "outcome_id": "",
        }
        store.append_decision(record)
        return record

    def test_closed_merged_creates_outcome(self):
        from tokensafe import review_github_app

        store = ReviewStore("acme/web")
        self._decision(store)
        payload = {
            "action": "closed",
            "repository": {"full_name": "acme/web"},
            "pull_request": {
                "number": 7,
                "title": "Add feature",
                "merged": True,
                "merge_commit_sha": "c" * 40,
                "created_at": "2026-12-03T00:00:00Z",
                "merged_at": "2026-12-03T01:00:00Z",
                "head": {"sha": "b" * 40},
                "base": {"sha": "a" * 40},
                "labels": [],
            },
        }
        with patch("tokensafe.review_github_app._pr_file_names", return_value=["app/core.py"]):
            result = review_github_app.handle_pr_closed_event(payload, token="t")
        self.assertTrue(result["processed"])
        outcome = store.get_outcome("d1")
        self.assertEqual(outcome["state"], "merged")
        self.assertEqual(outcome["time_to_merge_seconds"], 3600)

    def test_push_revert_marks_outcome(self):
        from tokensafe import review_github_app

        store = ReviewStore("acme/web")
        self._decision(store)
        store.upsert_outcome(
            review_contracts.outcome_record(
                decision_id="d1",
                repo="acme/web",
                pr=7,
                tier="tier_0",
                evaluator="cloud-files",
                merge_commit="c" * 40,
            )
            | {"files": ["app/core.py"]}
        )
        payload = {
            "repository": {"full_name": "acme/web"},
            "ref": "refs/heads/main",
            "commits": [
                {
                    "id": "d" * 40,
                    "message": 'Revert "Add feature" (#7)',
                    "modified": ["app/core.py"],
                    "added": [],
                    "removed": [],
                }
            ],
        }
        result = review_github_app.handle_push_event(payload)
        self.assertEqual(result["updated"], 1)
        self.assertTrue(store.get_outcome("d1")["reverted"])

    def test_codeowner_approval_enables_auto_merge(self):
        from tokensafe import review_github_app

        store = ReviewStore("acme/web")
        self._decision(store)
        payload = {
            "action": "submitted",
            "repository": {"full_name": "acme/web"},
            "review": {
                "state": "APPROVED",
                "submitted_at": "2026-12-03T02:00:00Z",
                "user": {"login": "alice", "type": "User"},
            },
            "pull_request": {
                "number": 7,
                "node_id": "PR_node",
                "head": {"sha": "b" * 40},
                "base": {"sha": "a" * 40},
                "user": {"login": "bob"},
            },
        }
        with patch("tokensafe.review_github_app._pr_file_names_checked", return_value=(["app/core.py"], True)), patch(
            "tokensafe.review_github_app._fetch_base_file_status",
            side_effect=[
                (200, "* @alice\n", "ok"),
                (200, '{"rollout": {"stage": "approval"}}', "ok"),
            ],
        ), patch(
            "tokensafe.review_github_app._enable_auto_merge", return_value={"status": 200}
        ) as merge:
            result = review_github_app.handle_review_event(payload, token="t")
        self.assertTrue(result["processed"])
        self.assertEqual(result["approval_source"], "codeowner")
        self.assertEqual(result["diff_hash"], "abc")
        self.assertEqual(result["tier"], "tier_0")
        event = store.pr_events(7)[-1]["payload"]
        self.assertEqual(event["decision_id"], "d1")
        self.assertEqual(event["diff_hash"], "abc")
        self.assertEqual(event["head_sha"], "b" * 40)
        self.assertTrue(merge.called)

    def test_non_codeowner_approval_does_not_merge(self):
        from tokensafe import review_github_app

        store = ReviewStore("acme/web")
        self._decision(store)
        payload = {
            "action": "submitted",
            "repository": {"full_name": "acme/web"},
            "review": {
                "state": "APPROVED",
                "user": {"login": "carol", "type": "User"},
            },
            "pull_request": {
                "number": 7,
                "node_id": "PR_node",
                "head": {"sha": "b" * 40},
                "base": {"sha": "a" * 40},
                "user": {"login": "bob"},
            },
        }
        with patch("tokensafe.review_github_app._pr_file_names_checked", return_value=(["app/core.py"], True)), patch(
            "tokensafe.review_github_app._fetch_base_file_status",
            side_effect=[
                (200, "* @alice\n", "ok"),
                (200, "{}", "ok"),
            ],
        ), patch(
            "tokensafe.review_github_app._enable_auto_merge", return_value={"status": 200}
        ) as merge:
            result = review_github_app.handle_review_event(payload, token="t")
        self.assertEqual(result["approval_source"], "rejected")
        self.assertFalse(merge.called)

    def test_stale_approval_never_merges(self):
        from tokensafe import review_github_app

        store = ReviewStore("acme/web")
        self._decision(store)  # the decision covers head b*40
        payload = {
            "action": "submitted",
            "repository": {"full_name": "acme/web"},
            "review": {
                "state": "APPROVED",
                "user": {"login": "alice", "type": "User"},
            },
            "pull_request": {
                "number": 7,
                "node_id": "PR_node",
                "head": {"sha": "c" * 40},
                "base": {"sha": "a" * 40},
                "user": {"login": "bob"},
            },
        }
        with patch("tokensafe.review_github_app._enable_auto_merge", return_value={"status": 200}) as merge:
            result = review_github_app.handle_review_event(payload, token="t")
        self.assertEqual(result["approval_source"], "stale_revision")
        self.assertFalse(result["auto_merge"])
        self.assertEqual(result["head_sha"], "b" * 40)
        self.assertEqual(result["review_head_sha"], "c" * 40)
        self.assertEqual(result["diff_hash"], "abc")
        self.assertFalse(merge.called)
        event = store.pr_events(7)[-1]["payload"]
        self.assertEqual(event["diff_hash"], "abc")
        self.assertEqual(event["review_head_sha"], "c" * 40)


if __name__ == "__main__":
    unittest.main()
