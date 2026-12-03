"""GitLab self-hosted: webhook token, payload translation, MR evaluation."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from tokensafe import review_gitlab
from tokensafe.review_gate import evaluate_review  # noqa: F401  (import parity check)


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


def _init(path: str, files: dict) -> None:
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "dev@tokensafe.test")
    _git(path, "config", "user.name", "TokenSafe Test")
    for rel, body in files.items():
        target = os.path.join(path, rel)
        os.makedirs(os.path.dirname(target) or path, exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(body)
    _git(path, "add", ".")
    _git(path, "commit", "-m", "init")


class TestWebhookToken(unittest.TestCase):
    def test_constant_time_token_check(self):
        self.assertTrue(review_gitlab.verify_webhook_token("s3cret", "s3cret"))
        self.assertFalse(review_gitlab.verify_webhook_token("s3cret", "other"))
        self.assertFalse(review_gitlab.verify_webhook_token("", ""))
        self.assertFalse(review_gitlab.verify_webhook_token("s3cret", ""))


class TestPayloadTranslation(unittest.TestCase):
    def test_closed_payload(self):
        payload = {
            "project": {"path_with_namespace": "group/proj"},
            "labels": [{"title": "incident"}],
            "object_attributes": {
                "iid": 7,
                "title": "Fix login",
                "state": "merged",
                "merge_commit_sha": "c" * 40,
                "created_at": "2024-01-01T00:00:00Z",
                "merged_at": "2024-01-01T01:00:00Z",
                "last_commit": {"id": "b" * 40},
                "diff_refs": {"base_sha": "a" * 40},
                "author": {"username": "bob"},
            },
        }
        translated = review_gitlab.translate_closed(payload)
        self.assertEqual(translated["action"], "closed")
        self.assertEqual(translated["repository"]["full_name"], "group/proj")
        pr = translated["pull_request"]
        self.assertEqual(pr["number"], 7)
        self.assertTrue(pr["merged"])
        self.assertEqual(pr["labels"], [{"name": "incident"}])
        self.assertEqual(pr["user"]["login"], "bob")

    def test_push_payload(self):
        payload = {
            "project": {"path_with_namespace": "group/proj"},
            "ref": "refs/heads/main",
            "commits": [
                {"id": "d" * 40, "message": 'Revert "Fix login"', "modified": ["auth/session.py"], "added": [], "removed": []}
            ],
        }
        translated = review_gitlab.translate_push(payload)
        self.assertEqual(translated["repository"]["full_name"], "group/proj")
        self.assertEqual(translated["commits"][0]["message"], 'Revert "Fix login"')
        self.assertEqual(translated["commits"][0]["modified"], ["auth/session.py"])

    def test_dispatch_ignores_unknown_event(self):
        self.assertTrue(review_gitlab.dispatch_gitlab_event("wiki_page", {})["ignored"])


class TestApiHelpers(unittest.TestCase):
    def test_target_policy_reads_json(self):
        with patch.object(review_gitlab, "_gl_request", return_value=(200, '{"mode":"enforce"}')):
            policy = review_gitlab.fetch_target_policy(1, "main", "token")
        self.assertEqual(policy["mode"], "enforce")

    def test_target_policy_missing(self):
        with patch.object(review_gitlab, "_gl_request", return_value=(404, {"error": "404 File Not Found"})):
            self.assertIsNone(review_gitlab.fetch_target_policy(1, "main", "token"))

    def test_commit_status_folding(self):
        statuses = [
            {"name": "test", "status": "failed"},
            {"name": "lint", "status": "success"},
            {"name": "deploy", "status": "running"},
        ]
        with patch.object(review_gitlab, "_gl_request", return_value=(200, statuses)):
            evidence = review_gitlab.fetch_commit_status(1, "a" * 40, "token")
        self.assertEqual(evidence["status"], "failed")
        self.assertEqual(evidence["failing"], ["test"])
        self.assertEqual(evidence["provider"], "gitlab")

    def test_commit_status_pending_and_passed(self):
        with patch.object(review_gitlab, "_gl_request", return_value=(200, [{"name": "test", "status": "running"}])):
            self.assertEqual(review_gitlab.fetch_commit_status(1, "a" * 40, "t")["status"], "pending")
        with patch.object(review_gitlab, "_gl_request", return_value=(200, [{"name": "test", "status": "success"}])):
            self.assertEqual(review_gitlab.fetch_commit_status(1, "a" * 40, "t")["status"], "passed")
        with patch.object(review_gitlab, "_gl_request", return_value=(200, [])):
            self.assertEqual(review_gitlab.fetch_commit_status(1, "a" * 40, "t")["status"], "skipped")


class TestMergeRequestEvaluation(unittest.TestCase):
    def _payload(self, bare: str, head_sha: str) -> dict:
        return {
            "object_attributes": {
                "iid": 1,
                "action": "open",
                "target_branch": "main",
                "last_commit": {"id": head_sha},
                "author": {"username": "bob"},
            },
            "project": {
                "id": 42,
                "path_with_namespace": "group/proj",
                "git_http_url": "file://" + bare,
            },
        }

    def test_clean_tier0_arms_merge_when_pipeline_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _init(
                src,
                {
                    ".tokensafe/review.json": json_policy(),
                    "README.md": "# Project\n",
                },
            )
            _git(src, "checkout", "-q", "-b", "feature")
            with open(os.path.join(src, "README.md"), "a", encoding="utf-8") as fh:
                fh.write("More docs.\n")
            _git(src, "commit", "-am", "docs: expand readme")
            head_sha = _git(src, "rev-parse", "HEAD").strip()
            bare = os.path.join(tmp, "remote.git")
            subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
            _git(src, "push", "-q", bare, "main")
            _git(src, "push", "-q", bare, "feature:refs/merge-requests/1/head")

            env = {"TOKENSAFE_REVIEW_DATA_DIR": os.path.join(tmp, "data"), "GITLAB_TOKEN": "glpat-test"}
            with patch.dict(os.environ, env), patch.object(
                review_gitlab, "_gl_request", return_value=(200, [])
            ), patch.object(
                review_gitlab, "publish_status", return_value={"state": "success"}
            ) as status_mock, patch.object(
                review_gitlab, "publish_note", return_value={"status": 201}
            ), patch.object(
                review_gitlab, "label_mr", return_value={"status": 200}
            ), patch.object(
                review_gitlab, "request_reviewers", return_value={"skipped": True}
            ), patch.object(
                review_gitlab, "merge_when_pipeline_succeeds", return_value={"armed": True}
            ) as merge_mock, patch(
                "tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})
            ):
                result = review_gitlab.handle_merge_request_event(self._payload(bare, head_sha))

            self.assertTrue(result["processed"])
            self.assertEqual(result["tier"], "tier_0")
            self.assertEqual(result["action"], "enable_auto_merge")
            status_mock.assert_called_once()
            merge_mock.assert_called_once()

    def test_ci_failure_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _init(src, {".tokensafe/review.json": json_policy(), "README.md": "# P\n"})
            _git(src, "checkout", "-q", "-b", "feature")
            with open(os.path.join(src, "README.md"), "a", encoding="utf-8") as fh:
                fh.write("Docs.\n")
            _git(src, "commit", "-am", "docs")
            head_sha = _git(src, "rev-parse", "HEAD").strip()
            bare = os.path.join(tmp, "remote.git")
            subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
            _git(src, "push", "-q", bare, "main")
            _git(src, "push", "-q", bare, "feature:refs/merge-requests/1/head")

            def fake_api(method, path, token, body=None, **kwargs):
                if "statuses" in path:
                    return 200, [{"name": "unit", "status": "failed"}]
                return 200, {}

            env = {"TOKENSAFE_REVIEW_DATA_DIR": os.path.join(tmp, "data"), "GITLAB_TOKEN": "glpat-test"}
            with patch.dict(os.environ, env), patch.object(
                review_gitlab, "_gl_request", side_effect=fake_api
            ), patch.object(
                review_gitlab, "publish_status", return_value={"state": "failed"}
            ) as status_mock, patch.object(
                review_gitlab, "publish_note", return_value={}
            ), patch.object(
                review_gitlab, "label_mr", return_value={}
            ), patch.object(
                review_gitlab, "merge_when_pipeline_succeeds", return_value={"armed": True}
            ) as merge_mock, patch(
                "tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})
            ):
                result = review_gitlab.handle_merge_request_event(self._payload(bare, head_sha))

            self.assertFalse(result["gate_passed"])
            self.assertEqual(result["action"], "none")
            self.assertEqual(status_mock.call_args[0][3].action, "none")
            merge_mock.assert_not_called()


class TestApproval(unittest.TestCase):
    def _seed(self, tmp: str) -> None:
        from tokensafe.review_github_app import _store_for

        with patch.dict(os.environ, {"TOKENSAFE_REVIEW_DATA_DIR": os.path.join(tmp, "data")}):
            store = _store_for("group/proj")
            store.append_decision(
                {
                    "decision_id": "gl-dec-1",
                    "ts": 1,
                    "repo": "group/proj",
                    "pr": 5,
                    "base_sha": "a" * 40,
                    "head_sha": "b" * 40,
                    "diff_hash": "x",
                    "tier": "tier_0",
                    "score": 3,
                    "stage": "approval",
                    "action": "request_approval",
                    "mode": "enforce",
                    "gate_passed": True,
                    "policy_hash": "ph",
                    "policy_source": "base",
                    "evaluator": "engine-graph",
                    "signals": ["files"],
                    "rules_fired": [],
                    "findings": [],
                    "critic_status": "disabled",
                    "tests_check": "skipped",
                    "ci_checks": "skipped",
                    "actor": {"type": "system", "id": ""},
                    "merge_commit": "",
                    "outcome_id": "",
                }
            )

    def _payload(self, approver: str) -> dict:
        return {
            "object_attributes": {
                "iid": 5,
                "target_branch": "main",
                "last_commit": {"id": "b" * 40},
            },
            "project": {"id": 42, "path_with_namespace": "group/proj"},
            "user": {"username": approver},
        }

    def test_codeowner_approval_arms_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._seed(tmp)
            env = {"TOKENSAFE_REVIEW_DATA_DIR": os.path.join(tmp, "data"), "GITLAB_TOKEN": "glpat-test"}

            def fake_api(method, path, token, body=None, **kwargs):
                if "merge_requests/5" in path and method == "GET":
                    return 200, {"author": {"username": "bob"}}
                return 200, {}

            with patch.dict(os.environ, env), patch.object(
                review_gitlab, "_gl_request", side_effect=fake_api
            ), patch.object(
                review_gitlab, "fetch_target_file", return_value="* @alice\n"
            ), patch.object(
                review_gitlab, "merge_when_pipeline_succeeds", return_value={"armed": True}
            ) as merge_mock:
                result = review_gitlab.handle_approval(self._payload("alice"))
            self.assertTrue(result["auto_merge"])
            self.assertEqual(result["approval_source"], "codeowner")
            merge_mock.assert_called_once()

    def test_author_cannot_self_approve(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._seed(tmp)
            env = {"TOKENSAFE_REVIEW_DATA_DIR": os.path.join(tmp, "data"), "GITLAB_TOKEN": "glpat-test"}

            def fake_api(method, path, token, body=None, **kwargs):
                if "merge_requests/5" in path and method == "GET":
                    return 200, {"author": {"username": "bob"}}
                return 200, {}

            with patch.dict(os.environ, env), patch.object(
                review_gitlab, "_gl_request", side_effect=fake_api
            ), patch.object(
                review_gitlab, "fetch_target_file", return_value="* @alice\n"
            ), patch.object(
                review_gitlab, "merge_when_pipeline_succeeds", return_value={"armed": True}
            ) as merge_mock:
                result = review_gitlab.handle_approval(self._payload("bob"))
            self.assertFalse(result["auto_merge"])
            self.assertEqual(result["reason"], "approval rejected by CODEOWNER policy")
            merge_mock.assert_not_called()


def json_policy() -> str:
    return '{"mode": "enforce", "rollout": {"stage": "full"}}\n'


class TestPlatformAdapters(unittest.TestCase):
    def _report(self):
        from types import SimpleNamespace

        return SimpleNamespace(tier="tier_1", allowed=True, mode="enforce", action="label", gate_passed=True)

    def test_gitlab_adapter(self):
        from tokensafe.review_platform import ReviewPlatform

        platform = review_gitlab.GitLabPlatform(42, 7, token="glpat-test", head_sha="c" * 40)
        self.assertIsInstance(platform, ReviewPlatform)
        with patch.object(review_gitlab, "publish_status", return_value={"state": "success"}) as status, patch.object(
            review_gitlab, "publish_note", return_value={"status": 201}
        ) as note, patch.object(
            review_gitlab, "label_mr", return_value={"status": 200}
        ), patch.object(
            review_gitlab, "merge_when_pipeline_succeeds", return_value={"armed": True}
        ) as merge:
            out = platform.publish({"report": self._report(), "markdown": "brief"})
            self.assertIn("status", out)
            status.assert_called_once()
            note.assert_called_once()
            armed = platform.enable_merge({"report": self._report()})
            self.assertTrue(armed["armed"])
            merge.assert_called_once()

    def test_github_adapter(self):
        from tokensafe import review_github_app
        from tokensafe.review_platform import ReviewPlatform

        platform = review_github_app.GitHubPlatform("acme", "api", 9, "d" * 40, "token", "node-1")
        self.assertIsInstance(platform, ReviewPlatform)
        with patch.object(
            review_github_app, "publish_pr_review", return_value={"check_run": {"status": 201}}
        ) as publish, patch.object(
            review_github_app, "_request_reviewers", return_value={"requested": ["alice"]}
        ) as reviewers, patch.object(
            review_github_app, "_enable_auto_merge", return_value={"status": 200}
        ) as merge:
            platform.publish({"report": self._report(), "head_sha": "e" * 40})
            self.assertEqual(publish.call_args.kwargs["head_sha"], "e" * 40)
            platform.request_reviewers(["alice"])
            reviewers.assert_called_once()
            platform.enable_merge({"report": self._report()})
            merge.assert_called_once()



class TestWebhookDeliveryDedupe(unittest.TestCase):
    SECRET = "test-webhook-secret"

    def setUp(self):
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), review_gitlab._make_gitlab_handler(self.SECRET)
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.dispatched: list = []
        patcher = patch.object(review_gitlab, "dispatch_gitlab_event", side_effect=self._dispatch)
        self.dispatch_patch = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _dispatch(self, event, payload, token=None):
        self.dispatched.append((event, payload))
        return {"ok": True}

    def _post(self, body, headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            conn.request(
                "POST",
                "/webhook/gitlab",
                body=json.dumps(body),
                headers={"X-Gitlab-Token": self.SECRET, **headers},
            )
            response = conn.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            conn.close()

    def test_retry_with_same_webhook_id_is_processed_once(self):
        body = {"object_kind": "merge_request", "object_attributes": {"iid": 11, "action": "open"}}
        headers = {
            "X-Gitlab-Event": "Merge Request Hook",
            "webhook-id": "wh-retry-1",
            "X-Gitlab-Event-UUID": "uuid-retry-1",
        }
        self.assertEqual(self._post(body, headers)[0], 200)
        status, payload = self._post(body, headers)
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("duplicate"))
        self.assertEqual(len(self.dispatched), 1)

    def test_idempotency_key_header_is_honored(self):
        body = {"object_kind": "push", "before": "a" * 40, "after": "b" * 40}
        headers = {"X-Gitlab-Event": "Push Hook", "Idempotency-Key": "ik-retry-1"}
        self.assertEqual(self._post(body, headers)[0], 200)
        _, payload = self._post(body, headers)
        self.assertTrue(payload.get("duplicate"))
        self.assertEqual(len(self.dispatched), 1)

    def test_legacy_gitlab_without_idempotency_headers_uses_body_hash(self):
        body = {"object_kind": "pipeline", "object_attributes": {"id": 501, "status": "success"}}
        headers = {"X-Gitlab-Event": "Pipeline Hook"}
        self.assertEqual(self._post(body, headers)[0], 200)
        _, payload = self._post(body, headers)
        self.assertTrue(payload.get("duplicate"))
        self.assertEqual(len(self.dispatched), 1)

    def test_recursive_delivery_sharing_event_uuid_is_dropped(self):
        # Our own label write fires a second MR webhook: new delivery id, same
        # event UUID. It must not re-enter the gate and loop.
        first = {"object_kind": "merge_request", "object_attributes": {"iid": 12, "action": "open"}}
        recursion = {
            "object_kind": "merge_request",
            "object_attributes": {"iid": 12, "action": "update"},
            "labels": [{"title": "tokensafe:tier-0"}],
        }
        self.assertEqual(
            self._post(
                first,
                {
                    "X-Gitlab-Event": "Merge Request Hook",
                    "webhook-id": "wh-recursion-a",
                    "X-Gitlab-Event-UUID": "uuid-recursion",
                },
            )[0],
            200,
        )
        _, payload = self._post(
            recursion,
            {
                "X-Gitlab-Event": "Merge Request Hook",
                "webhook-id": "wh-recursion-b",
                "X-Gitlab-Event-UUID": "uuid-recursion",
            },
        )
        self.assertTrue(payload.get("duplicate"))
        self.assertEqual(len(self.dispatched), 1)

    def test_distinct_events_are_both_processed(self):
        headers = {"X-Gitlab-Event": "Merge Request Hook"}
        self._post(
            {"object_kind": "merge_request", "object_attributes": {"iid": 13}},
            {**headers, "webhook-id": "wh-distinct-a", "X-Gitlab-Event-UUID": "uuid-distinct-a"},
        )
        _, payload = self._post(
            {"object_kind": "merge_request", "object_attributes": {"iid": 14}},
            {**headers, "webhook-id": "wh-distinct-b", "X-Gitlab-Event-UUID": "uuid-distinct-b"},
        )
        self.assertFalse(payload.get("duplicate", False))
        self.assertEqual(len(self.dispatched), 2)

    def test_wrong_token_is_rejected_before_dedupe(self):
        status, _ = self._post(
            {"object_kind": "merge_request"},
            {"X-Gitlab-Token": "wrong", "X-Gitlab-Event": "Merge Request Hook"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(self.dispatched, [])


if __name__ == "__main__":
    unittest.main()
