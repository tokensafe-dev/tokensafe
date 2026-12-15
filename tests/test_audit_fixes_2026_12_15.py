"""Regression suite for the 2026-12-15 TokenSafe, OUMV, and Review Gatekeeper audit fixes."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import (
    compactor,
    mcp_server,
    oumv_brief,
    oumv_gateway,
    review_fix,
    review_gitlab,
    review_policy,
    review_store,
    review_waivers,
)


class TestCompactorAuditFixes(unittest.TestCase):
    def test_bare_token_word_does_not_force_jwt_trait(self):
        prompt = "Помоги уменьшить расход токен и ускорить ответы модели"
        out = compactor.PromptCompactor.compact(prompt, enable_distill=True, min_distill_tokens=1)
        self.assertNotIn("jwt", [t.lower() for t in (out.get("traits") or [])])

    def test_russian_negation_is_not_classified_as_destructive_confirm(self):
        prompt = "Нет, не надо удалять базу, просто объясни схему"
        out = compactor.PromptCompactor.compact(prompt, enable_distill=True, min_distill_tokens=1)
        self.assertNotEqual(out.get("action"), "CONFIRM")

    def test_audit_verb_before_debug_picks_audit_intent(self):
        prompt = "Провести полный аудит режима отладки и найти все ошибки"
        out = compactor.PromptCompactor.compact(prompt, enable_distill=True, min_distill_tokens=1)
        self.assertEqual(out.get("action"), "AUDIT")


class TestOUMVGatewayAuditFixes(unittest.TestCase):
    def test_sensitive_path_blocked_in_mutate_preview_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, ".env")
            with open(env_file, "w", encoding="utf-8") as fh:
                fh.write("FOO=bar\n")
            self.assertTrue(oumv_gateway.OUMVGateway._is_sensitive_path(tmp, env_file))
            self.assertTrue(oumv_gateway.OUMVGateway._is_sensitive_path(tmp, os.path.join(tmp, ".git", "config")))
            with self.assertRaises(RuntimeError):
                oumv_gateway.OUMVGateway.mutate(".env", replacement="FOO=baz", workspace_dir=tmp)
            prev = oumv_gateway.OUMVGateway.preview(".env", replacement="FOO=baz", workspace_dir=tmp)
            self.assertEqual(prev.get("error"), "SECURITY_VIOLATION")
            ver = oumv_gateway.OUMVGateway.verify(".env", workspace_dir=tmp)
            self.assertEqual(ver.get("status"), "FAILED")

    def test_probed_runtime_fails_closed_when_unbound(self):
        with tempfile.TemporaryDirectory() as ws_a, tempfile.TemporaryDirectory() as ws_b:
            hs_other = {"workspaceRoot": ws_b}
            self.assertFalse(
                oumv_gateway.OUMVGateway._probed_runtime_belongs_to(hs_other, "http://127.0.0.1:59999", ws_a)
            )
            hs_none = {}
            self.assertFalse(
                oumv_gateway.OUMVGateway._probed_runtime_belongs_to(hs_none, "http://127.0.0.1:59998", ws_a)
            )
            self.assertTrue(
                oumv_gateway.OUMVGateway._probed_runtime_belongs_to(
                    {"workspaceRoot": ws_a}, "http://127.0.0.1:59998", ws_a
                )
            )

    def test_rpc_call_sends_auth_token_and_rehandshakes_on_32011(self):
        seen_headers = []
        calls = []

        seen_payloads = []

        def fake_send(req, endpoint_url, timeout):
            seen_headers.append(dict(req.header_items()))
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            calls.append(endpoint_url)
            if len(calls) == 1:
                raise oumv_gateway.OUMVRpcError("missing session token", code=-32011)
            return {"ok": True}

        handshake_calls = [0]

        def fake_handshake(url, token=None):
            handshake_calls[0] += 1
            return {"sessionId": "sid-2", "sessionToken": "tok-2"}

        with patch.object(oumv_gateway.OUMVGateway, "_rpc_send", side_effect=fake_send), patch.object(
            oumv_gateway.OUMVGateway, "_handshake", side_effect=fake_handshake
        ):
            res = oumv_gateway.OUMVGateway._rpc_call(
                "http://127.0.0.1:59123/__oumv/rpc",
                "oumv/query",
                {"scope": "routes"},
                token="tok-1",
            )
        self.assertEqual(res, {"ok": True})
        self.assertEqual(seen_headers[0].get("X-oumv-auth-token"), "tok-1")
        self.assertEqual(seen_payloads[1]["params"].get("sessionId"), "sid-2")
        self.assertGreaterEqual(handshake_calls[0], 1)


class TestReviewWaiversAndPolicyAuditFixes(unittest.TestCase):
    def test_waivers_stored_out_of_repo_and_validated_on_read(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as ts_home:
            with patch.dict(os.environ, {"TOKENSAFE_HOME": ts_home}):
                wpath = review_waivers.waivers_path(ws)
                self.assertFalse(wpath.startswith(os.path.realpath(ws)))
                self.assertTrue(os.path.realpath(wpath).startswith(os.path.realpath(ts_home)))
                created = review_waivers.add_waiver(
                    ws, reason="emergency hotfix", pr=7, ttl_hours=12, actor="alice", now=1000.0
                )
                self.assertIsNotNone(review_waivers.active_waiver(ws, pr=7, now=1500.0))
                self.assertIsNone(review_waivers.active_waiver(ws, pr=7, now=1000.0 + 13 * 3600))
                tampered = [
                    {**created, "reason": ""},
                    {**created, "id": "w-bad-ttl", "reason": "ok", "expires_at": created["created_at"] + 99999999},
                ]
                review_waivers._save(ws, tampered)
                self.assertIsNone(review_waivers.active_waiver(ws, pr=7, now=1100.0))

    def test_security_blocked_blocks_syntax_but_not_tests(self):
        self.assertTrue(review_waivers.security_blocked([{"category": "syntax", "severity": "blocker"}]))
        self.assertTrue(review_waivers.security_blocked([{"category": "secret", "severity": "blocker"}]))
        self.assertTrue(review_waivers.security_blocked([{"category": "security", "severity": "blocker"}]))
        self.assertFalse(review_waivers.security_blocked([{"category": "tests", "severity": "blocker"}]))

    def test_policy_token_env_allowlist_and_save_config_strip(self):
        self.assertTrue(review_policy.is_safe_token_env("TOKENSAFE_AUDIT_TOKEN"))
        self.assertTrue(review_policy.is_safe_token_env("GITLAB_TOKEN"))
        self.assertTrue(review_policy.is_safe_token_env("MY_GH_TOKEN"))
        self.assertFalse(review_policy.is_safe_token_env("OPENAI_API_KEY"))
        self.assertFalse(review_policy.is_safe_token_env("DATABASE_URL"))
        with tempfile.TemporaryDirectory() as ws:
            cfg_path = review_policy.save_config(
                ws, {"mode": "enforce", "policy_hash": "spoof", "policy_source": "untrusted"}
            )
            with open(cfg_path, encoding="utf-8") as fh:
                saved = json.loads(fh.read())
            self.assertNotIn("policy_hash", saved)
            self.assertNotIn("policy_source", saved)


class TestReviewStoreAndFixAuditFixes(unittest.TestCase):
    def test_store_last_decision_hash_tail_seek_multi_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = review_store.ReviewStore("org/repo", root=tmp)
            last = None
            for idx in range(40):
                last = store.append_decision(
                    {
                        "decision_id": f"d-{idx}",
                        "pr": idx + 1,
                        "tier": "tier_1",
                        "score": 10,
                        "action": "label",
                        "payload_pad": "x" * 600,
                    }
                )
            self.assertGreater(os.path.getsize(store.decisions_path), 16384)
            self.assertEqual(store.last_decision_hash(), last["entry_hash"])
            with open(store.decisions_path, encoding="utf-8") as fh:
                records = [json.loads(line) for line in fh if line.strip()]
            problems = review_store.verify_chain(records)
            self.assertEqual(problems, [])
            self.assertEqual(len(records), 40)

    def test_review_fix_import_os_after_future_and_unquote_secret(self):
        src = '#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n"""Module doc."""\nfrom __future__ import annotations\n\nX = 1\n'
        updated = review_fix._ensure_python_import_os(src)
        self.assertIn("from __future__ import annotations", updated)
        self.assertLess(updated.index("from __future__ import annotations"), updated.index("import os"))
        self.assertLess(updated.index("import os"), updated.index("X = 1"))
        with tempfile.TemporaryDirectory() as ws:
            py_path = os.path.join(ws, "app.py")
            fake_tok = "ghp_" + "A" * 36
            with open(py_path, "w", encoding="utf-8") as fh:
                fh.write(f'TOKEN = "{fake_tok}"\n')
            raw_diff = (
                f'diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n+TOKEN = "{fake_tok}"\n'
            )
            edits, _manual = review_fix._secret_fixes(ws, raw_diff)
            self.assertTrue(edits)
            with open(py_path, encoding="utf-8") as fh:
                content_after = fh.read()
            self.assertIn("os.environ[", content_after)
            self.assertNotIn('"os.environ', content_after)


class TestReviewGitLabAndMCPAuditFixes(unittest.TestCase):
    def test_gitlab_handle_approval_guards_and_iso_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = review_store.ReviewStore("group/proj", root=os.path.join(tmp, "data"))
            store.append_decision(
                {"decision_id": "d-1", "pr": 5, "tier": "tier_1", "action": "request_approval", "files": ["src/a.py"]}
            )
            env = {"TOKENSAFE_REVIEW_DATA_DIR": os.path.join(tmp, "data"), "GITLAB_TOKEN": "glpat-" + "t" * 16}
            no_sha_payload = {
                "object_attributes": {"iid": 5, "target_branch": "main", "last_commit": {}},
                "project": {"id": 42, "path_with_namespace": "group/proj"},
                "user": {"username": "alice"},
            }
            with patch.dict(os.environ, env):
                r1 = review_gitlab.handle_approval(no_sha_payload)
            self.assertFalse(r1["auto_merge"])
            self.assertEqual(r1["reason"], "missing head_sha")

            sha_payload = {
                "object_attributes": {"iid": 5, "target_branch": "main", "last_commit": {"id": "a" * 40}},
                "project": {"id": 42, "path_with_namespace": "group/proj"},
                "user": {"username": "alice"},
            }
            with patch.dict(os.environ, env), patch.object(
                review_gitlab, "_gl_request", return_value=(200, {"author": {"username": "bob"}})
            ), patch.object(
                review_gitlab, "fetch_target_policy", return_value={"rollout": {"freeze": True}}
            ):
                r2 = review_gitlab.handle_approval(sha_payload)
            self.assertFalse(r2["auto_merge"])
            self.assertEqual(r2["reason"], "rollout frozen")

        plat = review_gitlab.GitLabPlatform(42, 5, token="glpat-" + "t" * 16)
        with patch.object(review_gitlab, "_gl_request", return_value=(200, [])) as mock_req:
            plat.fetch_outcomes(since=1700000000)
        called_path = mock_req.call_args.args[1]
        self.assertIn("2023-11-14T22%3A13%3A20Z", called_path)

        with self.assertRaises(ValueError):
            review_gitlab.clone_merge_request(
                {"git_http_url": "ext::sh -c id"}, 1, "main", "tok", "/tmp/unused"
            )

    def test_compact_conversation_rejects_outside_and_sensitive_paths(self):
        res_outside = mcp_server.handle_tool_call("compact_conversation", {"transcript_path": "/etc/passwd"})
        self.assertTrue(res_outside.get("isError"))
        ssh_candidate = os.path.join(os.path.expanduser("~"), ".ssh", "id_rsa")
        res_ssh = mcp_server.handle_tool_call("compact_conversation", {"transcript_path": ssh_candidate})
        self.assertTrue(res_ssh.get("isError"))

    def test_compact_brief_terminates_when_non_skeleton_exceeds_budget(self):
        huge_brief = {
            "target": "big.py",
            "skeleton": "def f(): pass\n" * 120,
            "exports": [{"name": f"sym_{i}", "detail": "x" * 600} for i in range(10)],
            "callSites": {"graph": [{"file": f"c_{i}.py", "snippet": "y" * 800} for i in range(10)], "textLevel": []},
        }
        compacted = oumv_brief._compact_brief(huge_brief)
        self.assertIn("skeleton", compacted)


if __name__ == "__main__":
    unittest.main()
