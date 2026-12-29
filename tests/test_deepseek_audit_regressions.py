"""Regression tests for DeepSeek + live stress + property-fuzzer audit fixes."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tokensafe import adapter_core, bounded_flock, file_state, metrics, quota_autopilot, review_gate, review_policy, review_safety, shared_workset, verify_cache
from tokensafe.cache_normalizer import PromptCacheNormalizer
from tokensafe.injection_frame import frame as frame_synthetic
from tokensafe.proxy_pkg import governor, ingress_compactor, loop_breaker, micro_offload, prompt_replay, providers, redaction, streaming, tool_compressor
from tokensafe.secret_redactor import SecretRedactor


class TestDeepSeekAuditRegressions(unittest.TestCase):
    def test_secret_redactor_db_idempotency_chunk_boundary_and_base64_guard(self):
        pg = "postgres://" + "admin:supersecret@db.internal:5432/prod"
        once, c1, _ = SecretRedactor.redact_text(pg)
        twice, c2, _ = SecretRedactor.redact_text(once)
        self.assertEqual(c1, 1)
        self.assertEqual(c2, 0)
        self.assertEqual(once, twice)

        # Secret straddling chunk boundary (90,000 chars) on a single line
        stripe = "sk_" + "live_" + "9" * 28
        prefix = "x" * 89_985
        suffix = "y" * 15_000
        big = prefix + " " + stripe + " " + suffix
        cleaned, cnt, types = SecretRedactor._redact_string(big)
        self.assertEqual(cnt, 1)
        self.assertIn("stripe_secret", types)
        self.assertNotIn(stripe, cleaned)

        # Secret embedded past the first 2KB or early in a >100KB blob must not be skipped
        hidden = ("A" * 5_000) + " " + ("AKIA" + "B" * 16) + " " + ("A" * 100_000)
        cleaned_h, cnt_h, _ = SecretRedactor._redact_string(hidden)
        self.assertGreaterEqual(cnt_h, 1)
        self.assertNotIn("AKIA" + "B" * 16, cleaned_h)
        early_hidden = ("A" * 100) + "-" + stripe + "-" + ("B" * 110_000)
        cleaned_eh, cnt_eh, _ = SecretRedactor._redact_string(early_hidden)
        self.assertGreaterEqual(cnt_eh, 1)
        self.assertNotIn(stripe, cleaned_eh)

        # PEM straddling 90,000 byte boundary is redacted intact
        pem_hdr = "-----BEGIN " + "PRI" + "VATE KEY-----"
        pem_ftr = "-----END " + "PRI" + "VATE KEY-----"
        pem = pem_hdr + "\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC\n" + pem_ftr
        big_pem = ("z" * 89_980) + "\n" + pem + "\n" + ("w" * 15_000)
        cleaned_p, cnt_p, _ = SecretRedactor._redact_string(big_pem)
        self.assertEqual(cnt_p, 1)
        self.assertNotIn("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC", cleaned_p)

    def test_adapter_core_fixes(self):
        # _extract_write_content handles unified keys and edits lists on non-MultiEdit tools
        content = adapter_core.extract_write_content(
            "apply_edits",
            {"edits": [{"replacement": "alpha"}, {"new_text": "beta"}, {"new_content": "gamma"}]},
        )
        self.assertEqual(content, "alpha\nbeta\ngamma")
        self.assertEqual(adapter_core.extract_write_content("Edit", {"new_text": "delta"}), "delta")

        # guard_write skips reading when mode == "off"
        with tempfile.TemporaryDirectory() as td:
            fp = os.path.join(td, "big.py")
            with open(fp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(f"x_{i} = {i}" for i in range(60)))
            with patch.dict(os.environ, {"TOKENSAFE_OUTPUT_GUARD": "off"}):
                with patch("builtins.open", side_effect=AssertionError("must not read when off")):
                    res = adapter_core.guard_write(fp, "y = 1\n" * 60)
                    self.assertEqual(res["decision"], "allow")

        # guard_pre_pr_command matches git global flags and gh -R
        with patch("tokensafe.review_policy.check_access", return_value={"allowed": False}):
            self.assertIsNone(adapter_core.guard_pre_pr_command("git -c core.hooksPath=/tmp --no-pager push origin main", "cc"))
            self.assertIsNone(adapter_core.guard_pre_pr_command("gh -R acme/api pr create", "cc"))

        # _slice_text_for_range returns "" when file exceeds max bytes
        with tempfile.TemporaryDirectory() as td:
            fp = os.path.join(td, "huge.txt")
            with open(fp, "w", encoding="utf-8") as fh:
                fh.write("a" * (adapter_core._READ_DEDUPE_MAX_BYTES + 10))
            self.assertEqual(adapter_core._slice_text_for_range(fp, "full", None, None), "")

        # guard_read detects junk target through symlink
        with tempfile.TemporaryDirectory() as td:
            real_lock = os.path.join(td, "package-lock.json")
            with open(real_lock, "w", encoding="utf-8") as fh:
                fh.write("{}")
            link_path = os.path.join(td, "alias.txt")
            os.symlink(real_lock, link_path)
            res = adapter_core.guard_read(link_path, agent="cc", cwd=td)
            self.assertEqual(res["decision"], "deny")

    def test_redaction_upstream_hint_and_prepend_list(self):
        msgs = [{"role": "system", "content": [{"type": "text", "text": "base"}]}]
        ok = redaction.prepend_system_context({}, msgs, lambda existing: ["ctx"] if "ctx" not in existing else [])
        self.assertTrue(ok)
        self.assertEqual(msgs[0]["content"][0]["text"], "ctx")
        self.assertEqual(msgs[0]["content"][1]["text"], "base")

        with patch.dict(os.environ, {"TOKENSAFE_ALLOW_LOCAL_UPSTREAM": ""}):
            for bad in (
                "http://[::ffff:127.0.0.1]:8080/v1",
                "http://[::ffff:169.254.169.254]/latest",
                "http://0x7f000001/v1",
            ):
                self.assertEqual(redaction.upstream_hint({redaction.UPSTREAM_HINT_HEADER: bad}), "", bad)

    def test_streaming_ids_and_providers_reasoning_role(self):
        t1 = streaming._OpenAISSEToAnthropicTranslator("claude")
        t2 = streaming._OpenAISSEToAnthropicTranslator("claude")
        self.assertNotEqual(t1._msg_id, t2._msg_id)
        c1 = streaming._AnthropicSSETranslator("claude")
        c2 = streaming._AnthropicSSETranslator("claude")
        self.assertNotEqual(c1._chunk_id, c2._chunk_id)

        out = providers._translate_responses_payload_to_openai({
            "model": "gpt-5",
            "input": [{"type": "reasoning", "summary": [{"type": "summary_text", "text": "step 1"}]}],
        })
        self.assertEqual(out["messages"][0]["role"], "assistant")
        self.assertIn("[Reasoning summary]:", out["messages"][0]["content"])

    def test_micro_offload_governor_ingress_and_tool_compressor(self):
        # micro_offload scans last 3 user turns for security-critical terms
        msgs = [
            {"role": "user", "content": "audit the auth token signing logic for vulnerabilities"},
            {"role": "assistant", "content": "Checking."},
            {"role": "user", "content": "continue"},
            {"role": "tool", "content": "ok"},
        ]
        with patch.dict(os.environ, {"TOKENSAFE_MICRO_OFFLOAD": "1"}):
            res = micro_offload.classify_offload_eligibility({}, msgs, gear=2)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["reason"], "security_critical")

        # governor dynamic stream usage providers
        with patch.dict(os.environ, {"TOKENSAFE_STREAM_USAGE_GENERIC": "0", "TOKENSAFE_STREAM_USAGE": "1"}):
            payload = {"stream": True}
            self.assertFalse(governor._ensure_stream_usage(payload, "generic"))
        with patch.dict(os.environ, {"TOKENSAFE_STREAM_USAGE_GENERIC": "1", "TOKENSAFE_STREAM_USAGE": "off"}):
            payload = {"stream": True}
            self.assertFalse(governor._ensure_stream_usage(payload, "openai"))

        # ingress_compactor preserves block order
        msg = {"content": [{"type": "image", "source": {"id": 1}}, {"type": "text", "text": "old"}]}
        ingress_compactor._set_result_text(msg, "new")
        self.assertEqual(msg["content"][0]["type"], "image")
        self.assertEqual(msg["content"][1]["text"], "new")

        # tool_compressor skips malformed string/list arguments and unwraps None to {}
        resp = {
            "choices": [{
                "message": {
                    "tool_calls": [
                        {"function": {"name": "ts_tool_invoke", "arguments": json.dumps({"name": "ok_a", "arguments": "{bad"})}},
                        {"function": {"name": "ts_tool_invoke", "arguments": json.dumps({"name": "ok_a", "arguments": [1, 2]})}},
                        {"function": {"name": "ts_tool_invoke", "arguments": json.dumps({"name": "ok_a", "arguments": None})}},
                    ]
                }
            }]
        }
        self.assertEqual(tool_compressor.demultiplex_tool_calls(resp, {"ok_a"}), 1)
        tcs = resp["choices"][0]["message"]["tool_calls"]
        self.assertEqual(tcs[0]["function"]["name"], "ts_tool_invoke")
        self.assertEqual(tcs[1]["function"]["name"], "ts_tool_invoke")
        self.assertEqual(tcs[2]["function"]["name"], "ok_a")
        self.assertEqual(json.loads(tcs[2]["function"]["arguments"]), {})

    def test_prompt_replay_scope_and_double_frame_guard(self):
        prompt_replay.reset_prompt_replay_cache()
        prompt_replay.put_cached_prompt_replacement("hello world", "compacted_a", scope="s1|m1")
        self.assertEqual(prompt_replay.get_cached_prompt_replacement("hello world", scope="s1|m1"), "compacted_a")
        self.assertIsNone(prompt_replay.get_cached_prompt_replacement("hello world", scope="s2|m1"))

        framed_cached = frame_synthetic("already framed") + "\ncompacted ask"
        prompt_replay.put_cached_prompt_replacement("raw ask", framed_cached, scope="s1|m1")
        msgs = [
            {"role": "user", "content": frame_synthetic("note") + "\nraw ask"},
            {"role": "assistant", "content": "ok"},
        ]

        def _unwrap(m):
            def _setter(val):
                m["content"] = val
            return m["content"], _setter

        count = prompt_replay.replay_historical_user_prompts(msgs, _unwrap, scope="s1|m1")
        self.assertEqual(count, 1)
        self.assertEqual(msgs[0]["content"].count("[TokenSafe"), 1)

    def test_loop_breaker_and_cache_normalizer(self):
        # Empty prefixes must not report stable 100% cache hit
        self.assertFalse(PromptCacheNormalizer.validate_prefix_stability([], []))

        # Check 2 skips repeated_error when 3 completely different tools ran
        msgs = [
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "t1", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "Error: boom", "_tokensafe_is_error": True},
            {"role": "assistant", "tool_calls": [{"id": "c2", "function": {"name": "t2", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c2", "content": "Error: boom", "_tokensafe_is_error": True},
            {"role": "assistant", "tool_calls": [{"id": "c3", "function": {"name": "t3", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c3", "content": "Error: boom", "_tokensafe_is_error": True},
        ]
        _, st = loop_breaker.detect_and_nudge_loop(msgs)
        self.assertFalse(st["nudged"])

    def test_review_gate_policy_safety(self):
        # review_gate checks license before critic cache
        with patch.object(review_gate.LicenseManager, "get_active_license_key", return_value=""):
            with patch.object(review_gate, "_load_critic_cache", side_effect=AssertionError("must check license first")):
                status, findings = review_gate.run_semantic_critic("diff", cache_key="k1")
        self.assertEqual(status, "skipped_no_license")
        self.assertEqual(findings, [])

        # _parse_critic_findings uses raw_decode and ignores trailing prose braces
        parsed, ok = review_gate._parse_critic_findings(
            'Note {not json} result: {"findings": [{"file": "a.py", "line": 3, "severity": "warning", "category": "bug"}]} trailing {brace}'
        )
        self.assertTrue(ok)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].file, "a.py")

        # review_policy rejects non-dict audit/platforms/gitlab
        val = review_policy.validate_policy_config({"audit": "bad", "platforms": ["bad"]})
        self.assertFalse(val["valid"])
        self.assertTrue(any("audit must be an object" in e for e in val["errors"]))
        self.assertTrue(any("platforms must be an object" in e for e in val["errors"]))

        # review_safety rejects @{..} git ref and scrubs expanded secrets
        with self.assertRaises(ValueError):
            review_safety.validate_git_ref("@{1}..HEAD")
        cleaned = review_safety.scrub_subprocess_env({
            "MY_APP_CREDENTIAL": "secret",
            "SLACK_WEBHOOK_URL": "https://hooks.slack.com/x",
            "PATH": "/usr/bin",
        })
        self.assertNotIn("MY_APP_CREDENTIAL", cleaned)
        self.assertNotIn("SLACK_WEBHOOK_URL", cleaned)
        self.assertIn("PATH", cleaned)

    def test_verify_cache_locks_file_state_workset_metrics_quota(self):
        # verify_cache keeps entries when TTL_SECONDS <= 0
        with tempfile.TemporaryDirectory() as td:
            vc_path = os.path.join(td, "vc.json")
            with patch.object(verify_cache, "_path", return_value=vc_path), patch.object(verify_cache, "TTL_SECONDS", 0):
                with verify_cache._locked_state() as ctx:
                    self.assertIsNotNone(ctx)
                    data, save = ctx
                    data["entries"]["k1"] = {"ts": time.time()}
                    save()
                saved = json.loads(open(vc_path, "r", encoding="utf-8").read())
                self.assertIn("k1", saved["entries"])

        # quota_autopilot clamps future clock skew within 1h
        now = 1_700_000_000.0
        pruned = quota_autopilot._prune_events([[now + 1800.0, 5.0], [now + 7200.0, 9.0]], now)
        self.assertEqual(pruned, [[now, 5.0]])

        # shared_workset uses per-path locks
        l1 = shared_workset._ws_lock_for("/tmp/a.json")
        l2 = shared_workset._ws_lock_for("/tmp/b.json")
        self.assertIsNot(l1, l2)

        # metrics _INITIALIZED_METRICS_DBS stays a set and re-inits on inode replacement
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "m.db")
            t1 = metrics.MetricsTracker(dbp)
            t1.close()
            self.assertIsInstance(metrics._INITIALIZED_METRICS_DBS, set)
            self.assertIn(dbp, metrics._INITIALIZED_METRICS_DBS)
            os.unlink(dbp)
            t2 = metrics.MetricsTracker(dbp)
            t2.close()
            self.assertTrue(os.path.exists(dbp))

        # file_state check_stale skips oversized files without raising
        with tempfile.TemporaryDirectory() as td:
            fp = os.path.join(td, "big.bin")
            with open(fp, "wb") as fh:
                fh.write(b"x" * (file_state._MAX_FILE_BYTES + 1))
            self.assertIsNone(file_state.check_stale(fp))

        # bounded_flock POSIX does not retry unrelated OSError (e.g. EBADF)
        fake_fh = io.BytesIO(b"x")
        fake_fh.fileno = lambda: 999  # type: ignore[method-assign]
        with patch("fcntl.flock", side_effect=PermissionError("denied")):
            start = time.monotonic()
            self.assertEqual(bounded_flock.lock_file(fake_fh, 0.5), "")
            self.assertLess(time.monotonic() - start, 0.2)


if __name__ == "__main__":
    unittest.main()
