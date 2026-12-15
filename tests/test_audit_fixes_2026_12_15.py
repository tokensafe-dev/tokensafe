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


class TestPost51610PreInvocationAndRecovery(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ts_ws1_")
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": os.path.join(self._tmp.name, "data"),
            "TOKENSAFE_DB_PATH": os.path.join(self._tmp.name, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        from tokensafe import metrics as metrics_mod
        metrics_mod._INITIALIZED_METRICS_DBS.clear()

    def test_tocp_suppressed_by_default_outside_proxy_and_anti_stuck_dedupes_age_labels(self):
        from hooks.pre_invocation import _handle
        from tokensafe.mistakes import MistakesLedger
        import time as _time

        ws = os.path.join(self._tmp.name, "ws")
        os.makedirs(ws, exist_ok=True)
        MistakesLedger.record_failure(
            summary="Command failed: vite build crashed",
            file_path="vite.config.ts",
            project_root=ws,
        )
        res1 = _handle({
            "lastUserInput": "Please carefully refactor the entire authentication module to use async handlers across all routes",
            "conversationId": "ws1_conv_1",
            "invocationNum": 1,
            "cwd": ws,
        })
        s1 = json.dumps(res1)
        self.assertNotIn("[TOCP Compressed Intent]", s1)
        self.assertIn("[TokenSafe Anti-Stuck Guard", s1)

        # Even if relative age label changes on a new turn, identical dead-ends must not re-inject
        res2 = _handle({
            "lastUserInput": "Now check the second route in auth.ts and update the tests",
            "conversationId": "ws1_conv_1",
            "invocationNum": 1,
            "cwd": ws,
        })
        self.assertNotIn("[TokenSafe Anti-Stuck Guard", json.dumps(res2))

    def test_checkpoint_triggers_immediate_one_shot_restore(self):
        from tokensafe import compaction_recovery as recovery
        tp = os.path.join(self._tmp.name, "transcript_agy.jsonl")
        records = [
            {"step_index": 0, "type": "USER_INPUT", "content": "Redesign landing page"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/App.tsx"}}]},
            {"step_index": 2, "type": "CHECKPOINT", "content": "# Resuming from a compaction\nSummary of work"},
        ]
        with open(tp, "w", encoding="utf-8") as fh:
            for r in records:
                fh.write(json.dumps(r) + "\n")

        first = recovery.consume_digest("agy_cp_sess", tp, "antigravity", cwd=self._tmp.name)
        self.assertIsNotNone(first)
        self.assertIn("[TokenSafe Post-Compaction Restore]", first)
        second = recovery.consume_digest("agy_cp_sess", tp, "antigravity", cwd=self._tmp.name)
        self.assertIsNone(second)


class TestPost51610PreToolUseAndSkeletons(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ts_ws2_")
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": os.path.join(self._tmp.name, "data"),
            "TOKENSAFE_DB_PATH": os.path.join(self._tmp.name, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        from tokensafe import metrics as metrics_mod
        metrics_mod._INITIALIZED_METRICS_DBS.clear()

    def test_start_line_without_end_line_bounds_instead_of_reskeletonizing(self):
        from hooks.pre_tool_use import _handle as pre_tool_handle
        py_file = os.path.join(self._tmp.name, "big.py")
        with open(py_file, "w", encoding="utf-8") as fh:
            for i in range(280):
                fh.write(f"def fn_{i}(x):\n    return x + {i}\n")
        res = pre_tool_handle({
            "conversationId": "ws2_open",
            "cwd": self._tmp.name,
            "toolCall": {"name": "read_file", "args": {"Path": py_file, "StartLine": 1}},
        })
        self.assertEqual(res["decision"], "allow")
        self.assertIn("overwrite", res)
        self.assertEqual(res["overwrite"]["StartLine"], 1)
        self.assertEqual(res["overwrite"]["EndLine"], 150)
        self.assertNotIn("Path", res["overwrite"])

    def test_wide_range_clamped_and_deduped_and_css_skeletonized(self):
        from hooks.pre_tool_use import _handle as pre_tool_handle
        from tokensafe import protocol_enforcement as pe
        css_file = os.path.join(self._tmp.name, "app.css")
        with open(css_file, "w", encoding="utf-8") as fh:
            for i in range(350):
                fh.write(f".card-{i} {{\n  color: #111;\n  padding: 12px;\n}}\n")

        # Wide read in protocol_enforcement is caught
        facts = pe.read_facts({"Path": css_file, "StartLine": 1, "EndLine": 700}, cwd=self._tmp.name)
        self.assertIsNotNone(facts)
        self.assertTrue(facts.get("wide_range"))

        # In advise mode, StartLine=1 covering >=60% of CSS routes to skeletonizer
        r1 = pre_tool_handle({
            "conversationId": "ws2_css",
            "cwd": self._tmp.name,
            "toolCall": {"name": "read_file", "args": {"Path": css_file, "StartLine": 1, "EndLine": 1200}},
        })
        self.assertEqual(r1["decision"], "allow")
        self.assertIn("Path", r1.get("overwrite", {}))
        self.assertNotEqual(r1["overwrite"]["Path"], css_file)

        # Second identical read hits per-session dedupe cache stub
        r2 = pre_tool_handle({
            "conversationId": "ws2_css",
            "cwd": self._tmp.name,
            "toolCall": {"name": "read_file", "args": {"Path": css_file, "StartLine": 1, "EndLine": 1200}},
        })
        self.assertIn("read_cache", r2["overwrite"]["Path"])

        # Mid-file wide range clamps to max 200 lines
        r3 = pre_tool_handle({
            "conversationId": "ws2_css",
            "cwd": self._tmp.name,
            "toolCall": {"name": "read_file", "args": {"Path": css_file, "StartLine": 300, "EndLine": 800}},
        })
        self.assertEqual(r3["overwrite"]["StartLine"], 300)
        self.assertEqual(r3["overwrite"]["EndLine"], 499)

    def test_markdown_skeletonizer_folds_long_docs_and_skips_short_docs(self):
        from tokensafe.skeletonizer import Skeletonizer
        long_md = os.path.join(self._tmp.name, "GUIDE.md")
        with open(long_md, "w", encoding="utf-8") as fh:
            for s in range(15):
                fh.write(f"## Section {s}\n")
                for p in range(18):
                    fh.write(f"This is verbose explanatory prose line {p} describing layout rules and aesthetic details.\n")
                fh.write("```tsx\n" + "\n".join(f"const x{k} = {k};" for k in range(15)) + "\n```\n")
        skel_path, orig_t, skel_t = Skeletonizer.get_skeleton_file(long_md)
        self.assertIsNotNone(skel_path)
        self.assertLess(skel_t, orig_t * 0.7)
        with open(skel_path, "r", encoding="utf-8") as sf:
            txt = sf.read()
        self.assertIn("## Section 0 <!-- [L", txt)
        self.assertIn("prose lines folded", txt)
        self.assertIn("code lines folded", txt)

        short_md = os.path.join(self._tmp.name, "SHORT.md")
        with open(short_md, "w", encoding="utf-8") as fh:
            fh.write("# Short\n" + "- item\n" * 40)
        self.assertEqual(Skeletonizer.get_skeleton_file(short_md), (None, 0, 0))

    def test_guard_edit_rewrite_catches_large_absolute_edit_in_big_file(self):
        from tokensafe.adapter_core import guard_edit_rewrite
        big_ts = os.path.join(self._tmp.name, "render.ts")
        with open(big_ts, "w", encoding="utf-8") as fh:
            for i in range(1200):
                fh.write(f"export const line_{i} = 'value_{i}';\n")
        big_block = "\n".join(f"export const updated_{i} = 'longer_replacement_string_{i}';" for i in range(260))
        with patch.dict(os.environ, {"TOKENSAFE_OUTPUT_GUARD": "enforce"}):
            verdict = guard_edit_rewrite(
                big_ts,
                {"Edits": [{"Target": big_block, "Replacement": big_block}]},
                agent="antigravity",
                session_id="ws2_edit",
            )
        self.assertEqual(verdict["decision"], "ask")
        self.assertIn("start_line/end_line", verdict["reason"])


class TestPost51610McpEditAndCompute(unittest.TestCase):
    def test_rebase_edits_discovers_repo_root_when_known_roots_empty(self):
        from tokensafe import workspace_roots
        with tempfile.TemporaryDirectory(prefix="ts_ws3_repo_") as tmp:
            repo = os.path.join(tmp, "myrepo")
            os.makedirs(os.path.join(repo, ".git"), exist_ok=True)
            os.makedirs(os.path.join(repo, "src"), exist_ok=True)
            f = os.path.join(repo, "src", "app.py")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")
            edits, base, err = workspace_roots.rebase_edits(
                [{"path": f, "hunks": []}], cwd=None, roots=[]
            )
            self.assertIsNone(err)
            self.assertEqual(os.path.realpath(base), os.path.realpath(repo))
            self.assertEqual(edits[0]["path"], "src/app.py")

    def test_tool_timeout_covers_compute_and_edit_file_even_without_verify(self):
        self.assertGreaterEqual(
            mcp_server._tool_timeout("run_helper", {"action": "compute"}),
            15.0,
        )
        self.assertGreaterEqual(
            mcp_server._tool_timeout("edit_file", {"verify": "off"}),
            15.0,
        )


class TestPost51610ShellAndVision(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ts_ws4_")
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": os.path.join(self._tmp.name, "data"),
            "TOKENSAFE_DB_PATH": os.path.join(self._tmp.name, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_sanitizer_bounds_short_status_scoped_diff_and_verbose_inline_scripts(self):
        from tokensafe.command_sanitizer import CommandSanitizer
        s_cmd, _, _ = CommandSanitizer.sanitize("git -C /repo status --short")
        self.assertIsNotNone(s_cmd)
        self.assertIn("| head -n 200", s_cmd)

        d_cmd, _, _ = CommandSanitizer.sanitize("git -C /repo diff src/app.css")
        self.assertIsNotNone(d_cmd)
        self.assertIn("-U1", d_cmd)
        self.assertIn("| head -n 200", d_cmd)

        py_script = 'python3 -c "' + "x = 1; " * 15 + 'print(x)"'
        with patch.object(CommandSanitizer, "_is_tokensafe_available", return_value=True):
            w_cmd, _, _ = CommandSanitizer.sanitize(py_script)
        self.assertIsNotNone(w_cmd)
        self.assertTrue(w_cmd.startswith("tokensafe wrap "))

    def test_image_read_policy_ramps_and_detects_duplicate_pixels(self):
        from hooks import pre_tool_use
        imgs = []
        for idx in range(7):
            p = os.path.join(self._tmp.name, f"shot_{idx}.png")
            with open(p, "wb") as fh:
                fh.write(f"PNG_UNIQUE_{idx}".encode("utf-8"))
            imgs.append(p)
        edges = [pre_tool_use._image_read_policy(p, "vis_sess")[0] for p in imgs]
        self.assertEqual(edges[:2], [1024, 1024])
        self.assertEqual(edges[2:6], [768, 768, 768, 768])
        self.assertEqual(edges[6], 512)

        # Duplicate pixels under a new path get 384px + duplicate filename
        with open(imgs[0], "wb") as fh:
            fh.write(b"PNG_UNIQUE_0" * 16)
        pre_tool_use._image_read_policy(imgs[0], "vis_sess_hash")
        dup = os.path.join(self._tmp.name, "shot_dup.png")
        with open(dup, "wb") as fh:
            fh.write(b"PNG_UNIQUE_0" * 16)
        edge_dup, dup_name = pre_tool_use._image_read_policy(dup, "vis_sess_hash")
        self.assertEqual(edge_dup, 384)
        self.assertEqual(dup_name, "shot_0.png")


if __name__ == "__main__":
    unittest.main()
