"""Regression tests for TokenSafe v6.0.0 audit fixes."""
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import (
    burn_monitor,
    config_store,
    delta_read,
    diff_slicer,
    governor,
    intra_symbol,
    mcp_gateway,
    mcp_proxy,
    quota_autopilot,
    rule_marker,
    session_budgets,
    shared_workset,
    task_packet,
)
from tokensafe.format_parsers.structured_data import StructuredDataReducer
from tokensafe.proxy_pkg import micro_offload, tool_compressor


class TestV6AuditRegressions(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self._td.name}, clear=False)
        self._env.start()
        quota_autopilot.reset_state()
        delta_read.reset_delta_cache()

    def tearDown(self):
        self._env.stop()
        self._td.cleanup()

    def test_local_slm_url_blocks_non_loopback_and_file(self):
        os.environ.pop("TOKENSAFE_ALLOW_REMOTE_SLM", None)
        self.assertEqual(micro_offload._validate_slm_base_url("file:///etc/passwd"), "")
        self.assertEqual(micro_offload._validate_slm_base_url("http://169.254.169.254/latest/meta-data"), "")
        self.assertEqual(micro_offload._validate_slm_base_url("https://evil.example.com/v1"), "")
        self.assertEqual(
            micro_offload._validate_slm_base_url("http://127.0.0.1:11434/v1/chat/completions"),
            "http://127.0.0.1:11434/v1",
        )
        with self.assertRaises(ValueError):
            config_store.validate_config_updates({"local_slm_url": "http://169.254.169.254/"})

    def test_config_store_rejects_nan_inf_and_fractional_budgets(self):
        for bad in ("inf", "nan", "10.9", "-5"):
            with self.assertRaises(ValueError):
                config_store.validate_config_updates({"session_token_budget": bad})

    def test_quota_autopilot_ignores_short_rpm_429(self):
        quota_autopilot.set_plan("claude-max-5x", provider="anthropic", account_fp="acc_rpm")
        now = 1_700_000_000.0
        quota_autopilot.record_turn("anthropic", "claude-sonnet-4", account_fp="acc_rpm", wqu_override=25_000, now=now - 60)
        cal = quota_autopilot.record_rate_limit_signal(
            "anthropic", "claude-sonnet-4",
            status_code=429,
            headers={"retry-after": "3"},
            body_text="rate limit exceeded",
            account_fp="acc_rpm",
            now=now,
        )
        self.assertFalse(cal["calibrated"])

    def test_micro_context_preserves_tool_pairing(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "do 3 reads"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "function": {"name": "read_a", "arguments": "{}"}},
                    {"id": "c2", "function": {"name": "read_b", "arguments": "{}"}},
                    {"id": "c3", "function": {"name": "read_c", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
            {"role": "tool", "tool_call_id": "c2", "content": "r2"},
            {"role": "tool", "tool_call_id": "c3", "content": "r3"},
        ]
        micro = micro_offload.build_micro_context({"model": "haiku", "messages": msgs}, msgs, target_model="haiku")
        roles = [m["role"] for m in micro["messages"]]
        self.assertIn("assistant", roles)
        self.assertEqual(roles.count("tool"), 3)

    def test_demultiplex_requires_allowed_names_and_parses_string_args(self):
        resp = {
            "choices": [{
                "message": {
                    "tool_calls": [{
                        "function": {
                            "name": "ts_tool_invoke",
                            "arguments": '{"name":"foo","arguments":"{\\"x\\":1}"}',
                        }
                    }]
                }
            }]
        }
        self.assertEqual(tool_compressor.demultiplex_tool_calls(resp, allowed_names=None), 0)
        self.assertEqual(tool_compressor.demultiplex_tool_calls(resp, allowed_names={"foo"}), 1)
        fn = resp["choices"][0]["message"]["tool_calls"][0]["function"]
        self.assertEqual(fn["name"], "foo")
        self.assertEqual(fn["arguments"], '{"x": 1}')

    def test_graphql_reducer_does_not_eat_typescript(self):
        ts_src = "import { Foo } from './foo';\n" + "\n".join(
            f"export interface Model{i} {{\n  id: string;\n  name: string;\n  value: number;\n" + ("  extra: boolean;\n" * 12) + "}\n"
            for i in range(6)
        )
        out, ok = StructuredDataReducer.reduce_graphql_sdl(ts_src)
        self.assertFalse(ok)
        self.assertEqual(out, ts_src)

    def test_terraform_reducer_prioritizes_destroy_and_skips_errors(self):
        creates = [
            f"  # aws_s3_bucket.b{i} will be created\n  + resource \"aws_s3_bucket\" \"b{i}\" {{\n" + ("      a = 1\n" * 3) + "    }"
            for i in range(32)
        ]
        destroy = "  # aws_db_instance.prod must be replaced\n  -/+ resource \"aws_db_instance\" \"prod\" {\n      a = 1\n    }"
        plan = "Terraform will perform the following actions:\n\n" + "\n".join(creates + [destroy]) + "\nPlan: 33 to add, 0 to change, 1 to destroy.\n"
        out, ok = StructuredDataReducer.reduce_terraform_plan(plan)
        self.assertTrue(ok)
        self.assertIn("aws_db_instance.prod", out)

        plan_err = plan + "\nError: failed to read state\n"
        out_e, ok_e = StructuredDataReducer.reduce_terraform_plan(plan_err)
        self.assertFalse(ok_e)
        self.assertEqual(out_e, plan_err)

    def test_diff_slicer_does_not_hide_reordered_logic(self):
        hunk = [
            "-    lock.acquire()",
            "-    do_work()",
            "+    do_work()",
            "+    lock.acquire()",
        ]
        self.assertFalse(diff_slicer.DiffSlicer._is_formatting_or_import_reorder_hunk(hunk))

    def test_mcp_proxy_and_gateway_tokensafe_detection(self):
        self.assertFalse(mcp_proxy._looks_like_tokensafe(["node", "/work/tokensafe-app/other-mcp/index.js"]))
        self.assertTrue(mcp_proxy._looks_like_tokensafe(["python3", "-m", "tokensafe.mcp_server"]))
        self.assertTrue(mcp_gateway._is_tokensafe_server("ts", {"command": "python3", "args": ["-m", "tokensafe", "mcp"]}))

    def test_intra_symbol_multiline_typed_signature(self):
        body = "\n".join(f"        x{i} = {i}" for i in range(130))
        code = (
            "class Big:\n"
            "    def compute(\n"
            "        self,\n"
            "        a: int,\n"
            "        b: str,\n"
            "    ) -> bool:\n"
            f"{body}\n"
            "        return True\n"
        )
        res = intra_symbol.outline_python_class(code, "Big")
        self.assertIsNotNone(res)
        self.assertIn("b: str", res[0])

    def test_governor_epochs_path_uses_data_dir(self):
        ep = governor.ContextGovernor._epochs_path()
        self.assertTrue(ep.startswith(self._td.name))

    def test_rule_marker_rejects_generic_prose(self):
        self.assertFalse(rule_marker._has_full_rule_fingerprint("Remember: no hardcoded fallbacks in code."))
        self.assertTrue(rule_marker._has_full_rule_fingerprint("TOKENSAFE GRAPH-FIRST PROTOCOL"))

    def test_burn_monitor_msg_tokens_counts_anthropic_tool_blocks(self):
        msg = {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "hello world " * 40}],
        }
        self.assertGreater(burn_monitor._msg_tokens(msg), 50)

    def test_shared_workset_no_self_hit_on_empty_session(self):
        p = os.path.join(self._td.name, "a.py")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        self.assertTrue(shared_workset.publish_fact(self._td.name, p, session_id="", digest="digest"))
        self.assertIsNone(shared_workset.lookup_sibling_fact(self._td.name, p, session_id=""))

    def test_session_budgets_classify_and_atomic_warn(self):
        self.assertEqual(session_budgets.classify_session("mysubagentnotes"), "main")
        self.assertEqual(session_budgets.classify_session("subagent-abc123"), "subagent")
        with patch.dict(os.environ, {"TOKENSAFE_SESSION_TOKEN_BUDGET": "100"}):
            v1 = session_budgets.evaluate("sess-warn", tokens_this_request=85)
            v2 = session_budgets.evaluate("sess-warn", tokens_this_request=5)
            self.assertEqual(v1["decision"], "warn")
            self.assertEqual(v2["decision"], "allow")

    def test_task_packet_dedup_keywords_case_insensitive(self):
        kws = task_packet._extract_task_keywords("Auth auth AUTH token Token")
        self.assertEqual(kws, ["Auth", "token"])


if __name__ == "__main__":
    unittest.main()
