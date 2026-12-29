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

    def test_loop_breaker_ignores_error_word_in_successful_reads(self):
        from tokensafe.proxy_pkg import loop_breaker
        msgs = [
            {"role": "user", "content": "read files"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "function": {"name": "smart_read_file", "arguments": '{"path":"a.py"}'}}]},
            {"role": "tool", "tool_call_id": "1", "content": "def f():\n    except Exception as error:\n        return None"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "2", "function": {"name": "smart_read_file", "arguments": '{"path":"b.py"}'}}]},
            {"role": "tool", "tool_call_id": "2", "content": "def g():\n    except Exception as error:\n        return None"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "3", "function": {"name": "smart_read_file", "arguments": '{"path":"c.py"}'}}]},
            {"role": "tool", "tool_call_id": "3", "content": "def h():\n    except Exception as error:\n        return None"},
        ]
        _out, st = loop_breaker.detect_and_nudge_loop(msgs)
        self.assertFalse(st["nudged"])

    def test_diff_slicer_counts_plusplus_and_skips_non_posix_opt(self):
        hunk = ["-    --a;", "-    --b;", "+    ++a;", "+    ++b;"]
        self.assertFalse(diff_slicer.DiffSlicer._is_formatting_or_import_reorder_hunk(hunk))
        cmd, _s, _r = diff_slicer.DiffSlicer.optimize_git_diff_command("git diff | Select-Object -First 10")
        self.assertIsNone(cmd)

    def test_delta_read_clamps_end_line_to_file_length(self):
        text = "\n".join(f"line {i}" for i in range(1, 21))
        delta_read.record_delivered_slice("clamp-s", "/tmp/clamp.py", text, 1, 10)
        sub = delta_read.subtract_covered_ranges("clamp-s", "/tmp/clamp.py", text, 1, 9999)
        self.assertIsNotNone(sub)
        self.assertEqual(sub["unread_ranges"], [(11, 20)])

    def test_k8s_reducer_uses_metadata_name(self):
        doc = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: real-deploy\n  namespace: prod\n"
            "spec:\n  template:\n    spec:\n      containers:\n      - name: wrong-container\n        image: app:1\n"
        ) + ("        env: []\n" * 160)
        out, ok = StructuredDataReducer.reduce_k8s_yaml(doc)
        self.assertTrue(ok)
        self.assertIn("real-deploy", out)
        self.assertNotIn("wrong-container", out)

    def test_intra_symbol_brace_ignores_comments_and_strings(self):
        lines = ["class Svc {"] + [
            f"  // {{ fake\n  run{i}() {{\n    const s = '}}}}';\n    const x = {i};\n    return s + x;\n  }}"
            for i in range(25)
        ] + ["}"]
        res = intra_symbol.outline_brace_class("\n".join(lines), "Svc")
        self.assertIsNotNone(res)
        self.assertIn("run0()", res[0])
        self.assertIn("run24()", res[0])

    def test_mcp_proxy_ignores_notification_call_id_none(self):
        mcp_proxy._CALL_META.pop(None, None)
        mcp_proxy._remember_call({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "foo"}})
        self.assertNotIn(None, mcp_proxy._CALL_META)

    def test_mcp_gateway_wrap_conflict_fallback_and_init_error(self):
        import json as _json
        import queue as _q
        cfg_p = os.path.join(self._td.name, "mcp.json")
        gw_p = os.path.join(self._td.name, "gateway.json")
        with open(gw_p, "w", encoding="utf-8") as fh:
            _json.dump({"servers": {"srv": {"command": "echo", "args": ["old"]}}}, fh)
        with open(cfg_p, "w", encoding="utf-8") as fh:
            _json.dump({"mcpServers": {"srv": {"command": "echo", "args": ["new"]}, "other": {"command": "echo", "args": ["ok"]}}}, fh)
        with patch("shutil.which", return_value=None):
            res = mcp_gateway.wrap_client_config(cfg_p, gateway_config_path=gw_p)
        self.assertEqual(res["migrated"], ["other"])
        self.assertIn("srv", res["kept"])
        with open(cfg_p, "r", encoding="utf-8") as fh:
            updated = _json.load(fh)
        self.assertIn("-m", updated["mcpServers"]["tokensafe-gateway"]["args"])
        # Verify _recv_id_locked ignores bool True when waiting for int 1
        ch = mcp_gateway._ChildMCPClient("dummy", {"command": "echo"})
        ch._proc = object()  # type: ignore[assignment]
        ch._stdout_q = _q.Queue()
        ch._stdout_q.put('{"jsonrpc":"2.0","id":true,"result":{}}')
        ch._stdout_q.put('{"jsonrpc":"2.0","id":1,"result":{"ok":true}}')
        msg = ch._recv_id_locked(1)
        self.assertEqual(msg["result"], {"ok": True})
        ch._proc = None
        # Verify initialize error raises RuntimeError
        with patch.object(ch, "_start_locked"), patch.object(ch, "_send_locked"), \
             patch.object(ch, "_recv_id_locked", return_value={"jsonrpc": "2.0", "id": 1, "error": {"message": "bad init"}}):
            with self.assertRaises(RuntimeError):
                ch.request("tools/list", {})

    def test_mcp_gateway_cleanup_and_invalid_limit(self):
        gw = mcp_gateway.MCPGateway(servers={}, catalog_path=os.path.join(self._td.name, "cat.json"))
        resp = gw.handle_jsonrpc({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "mcp_discover", "arguments": {"query": "x", "limit": "abc"}}})
        self.assertEqual(resp["id"], 7)
        gw.close()

    def test_mcp_gateway_absorb_and_restore_dedup(self):
        import json as _json
        cfg_p = os.path.join(self._td.name, "host_mcp.json")
        gw_p = os.path.join(self._td.name, "abs_gw.json")
        with open(cfg_p, "w", encoding="utf-8") as fh:
            _json.dump({"mcpServers": {"a": {"command": "echo", "args": ["1"]}, "b": {"command": "echo", "args": ["2"]}}}, fh)
        link_p = os.path.join(self._td.name, "host_link.json")
        os.symlink(cfg_p, link_p)
        summary = mcp_gateway.absorb_host_mcp_configs(host_map={"h1": [cfg_p]}, gateway_config_path=gw_p, min_servers=2)
        self.assertEqual(summary["total_migrated"], 2)
        rest = mcp_gateway.restore_host_mcp_configs(host_map={"h1": [cfg_p, link_p]}, mark_optout=False)
        self.assertEqual(len(rest["restored"]), 1)


if __name__ == "__main__":
    unittest.main()
