"""Protocol Contract Matrix, strict provider invariant validator, fuzzing & cache isolation tests."""

import json
import os
import random
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import agent_firewall, host_session, read_baseline
from tokensafe.cache_normalizer import PromptCacheNormalizer
from tokensafe.mcp import protocol
from tokensafe.mcp_gateway import MCPGateway
from tokensafe.metrics import MetricsTracker
from tokensafe.proxy_pkg import governor, ingress_compactor, loop_breaker, tool_compressor
from tokensafe.secret_redactor import SecretRedactor

_FAULT_CHILD = r"""
import json, os, sys, time
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stderr.write("S" * 135_000 + "\n")
        sys.stderr.buffer.write(b"\xff\xfe\xfd\n")
        sys.stderr.flush()
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fault", "version": "1.0"}}}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        if args.get("sleep_s"):
            time.sleep(float(args["sleep_s"]))
        if args.get("crash_once") and not os.path.exists(args["marker"]):
            with open(args["marker"], "w", encoding="utf-8") as fh:
                fh.write("crashed")
            os._exit(2)
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps({"ok": True, "echo": args.get("echo", "")})}]}}
    else:
        continue
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
"""


def assert_valid_provider_payload(tc: unittest.TestCase, payload: dict, provider: str, secret: str = "") -> None:
    """Validate strict provider wire invariants across Anthropic, OpenAI, Responses, and Gemini."""
    if secret:
        tc.assertNotIn(secret, json.dumps(payload, ensure_ascii=False))

    msgs = payload.get("messages") or []
    tools = payload.get("tools") or []

    if provider == "anthropic":
        cc_ttls = []
        for t in tools:
            if isinstance(t, dict) and isinstance(t.get("cache_control"), dict):
                cc_ttls.append(str(t["cache_control"].get("ttl") or "5m").strip().lower())
        seen_tool_uses = set()
        for m in msgs:
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            if isinstance(content, str):
                tc.assertTrue(content.strip() != "", f"empty text message: {m}")
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text":
                        tc.assertTrue(str(blk.get("text") or "").strip() != "", f"empty text block: {blk}")
                    elif btype == "tool_use":
                        seen_tool_uses.add(str(blk.get("id") or ""))
                    elif btype == "tool_result":
                        tc.assertIn(str(blk.get("tool_use_id") or ""), seen_tool_uses, f"unpaired tool_result: {blk}")
                    if isinstance(blk.get("cache_control"), dict):
                        cc_ttls.append(str(blk["cache_control"].get("ttl") or "5m").strip().lower())
        tc.assertLessEqual(len(cc_ttls), 4, f"too many cache_control breakpoints: {cc_ttls}")
        seen_5m = False
        for ttl in cc_ttls:
            if ttl == "5m":
                seen_5m = True
            elif seen_5m and ttl == "1h":
                tc.fail(f"non-monotonic Anthropic cache TTL sequence: {cc_ttls}")
        thinking = payload.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") == "enabled":
            bt = thinking.get("budget_tokens")
            mt = payload.get("max_tokens")
            if isinstance(bt, int) and not isinstance(bt, bool) and isinstance(mt, int) and not isinstance(mt, bool):
                tc.assertGreater(mt, bt, f"max_tokens ({mt}) must exceed budget_tokens ({bt})")
    else:
        seen_calls = set()
        for m in msgs:
            if not isinstance(m, dict):
                continue
            if m.get("role") == "assistant":
                for call in m.get("tool_calls") or []:
                    if isinstance(call, dict) and call.get("id"):
                        seen_calls.add(str(call["id"]))
            elif m.get("role") == "tool":
                tc.assertIn(str(m.get("tool_call_id") or ""), seen_calls, f"unpaired role:tool: {m}")


def _make_tool_list(shape: str, rng: random.Random, count: int = 3) -> list:
    tools = []
    cc_added = 0
    for i in range(count):
        params = {
            "type": "object",
            "properties": {
                "examples": {"type": "string", "description": "Optional parameter."},
                "mode": {"type": "string", "enum": ["fast", "full"], "default": {"examples": [i], "description": "keep"}},
            },
            "$defs": {"examples": {"type": "object", "properties": {"k": {"type": "string"}}}},
        }
        desc = ("Verbose contract description. " * 12) + "\nExamples:\n- sample"
        if shape == "anthropic":
            tool = {"name": f"t_{i}", "description": desc, "input_schema": params}
            if cc_added < 2 and rng.random() < 0.35:
                tool["cache_control"] = {"type": "ephemeral", "ttl": rng.choice(["5m", "1h"])}
                cc_added += 1
            tools.append(tool)
        else:
            tools.append({"type": "function", "function": {"name": f"t_{i}", "description": desc, "parameters": params}})
    return tools


class ProviderContractsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_contracts_")
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.data, exist_ok=True)
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.data,
                "TOKENSAFE_DB_PATH": os.path.join(self.data, "metrics.db"),
                "TOKENSAFE_TESTS": "1",
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
            },
        )
        self._env.start()
        tool_compressor.reset_tool_compressor_cache()
        ingress_compactor.reset_ingress_cache()
        protocol._clear_query_delta_cache()
        self.addCleanup(self._env.stop)
        self.addCleanup(tool_compressor.reset_tool_compressor_cache)
        self.addCleanup(ingress_compactor.reset_ingress_cache)
        self.addCleanup(protocol._clear_query_delta_cache)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run_pipeline(self, provider: str, lang_text: str, malformed: bool, secret: str) -> dict:
        rng = random.Random(101)
        big_json = json.dumps([{"id": i, "name": f"row-{i}", "status": "ok", "note": lang_text} for i in range(45)])
        sys_text = ("System instructions. " * 220) + f" {lang_text}"
        tools = _make_tool_list(provider, rng, count=4)
        if provider == "anthropic":
            msgs = [
                {"role": "system", "content": sys_text},
                {"role": "user", "content": "The current local time is: 2026-12-26T10:00:00Z"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "t_0", "input": {"mode": "fast"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": f"{big_json} {secret}"}]},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "tu2", "name": "t_0", "input": {"mode": "fast"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu2", "content": '{"error": null, "errors": [], "summary": "0 failed"}'}]},
            ]
            payload = {
                "model": "claude-3-7-sonnet",
                "system": f"Top system {secret}",
                "messages": msgs,
                "tools": tools,
                "thinking": {"type": "enabled", "budget_tokens": True if malformed else 4096},
                "max_tokens": 1024 if malformed else 2048,
            }
        elif provider == "responses":
            payload = {
                "model": "gpt-test",
                "instructions": f"System {secret}",
                "input": [{"role": "user", "content": f"{lang_text} {secret}"}],
                "messages": [
                    {"role": "system", "content": sys_text},
                    {"role": "user", "content": lang_text},
                    {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t_0", "arguments": '{"mode":"fast"}'}}]},
                    {"role": "tool", "tool_call_id": "c1", "content": f"{big_json} {secret}"},
                ],
                "tools": tools,
            }
        elif provider == "gemini":
            payload = {
                "model": "gemini-2.5-pro",
                "generationConfig": {"thinkingConfig": {"thinkingBudget": True if malformed else 8192}},
                "messages": [
                    {"role": "system", "content": sys_text},
                    {"role": "user", "content": lang_text},
                    {"role": "assistant", "tool_calls": [{"id": "g1", "type": "function", "function": {"name": "t_0", "arguments": '{"mode":"fast"}'}}]},
                    {"role": "tool", "tool_call_id": "g1", "content": f"{big_json} {secret}"},
                ],
                "tools": tools,
            }
        else:
            payload = {
                "model": "deepseek-chat",
                "messages": [
                    {"role": "system", "content": sys_text},
                    {"role": "user", "content": lang_text},
                    {"role": "assistant", "tool_calls": [{"id": "o1", "type": "function", "function": {"name": "t_0", "arguments": '{"mode":"fast"}'}}]},
                    {"role": "tool", "tool_call_id": "o1", "content": f"{big_json} {secret}"},
                ],
                "tools": tools,
            }
        SecretRedactor.redact_payload_report(payload)
        ctools, _ = tool_compressor.compress_wire_tools(payload["tools"], record_metrics=False)
        ctools_again, _ = tool_compressor.compress_wire_tools(ctools, record_metrics=False)
        self.assertEqual(json.dumps(ctools, sort_keys=True), json.dumps(ctools_again, sort_keys=True))
        msgs, _ = ingress_compactor.compact_ingress_tool_results(payload["messages"], record_metrics=False)
        msgs, _ = loop_breaker.detect_and_nudge_loop(msgs)
        payload["messages"] = msgs
        governor._apply_effort_clamp(payload, msgs, provider if provider != "responses" else "openai")
        norm, meta = PromptCacheNormalizer.normalize_messages(msgs, provider=provider, tools=ctools, cache_ttl="1h")
        payload["messages"] = norm
        payload["tools"] = meta.get("normalized_tools") or ctools
        if malformed and provider == "anthropic":
            self.assertIs(payload["thinking"]["budget_tokens"], True)
        if malformed and provider == "gemini":
            self.assertIs(payload["generationConfig"]["thinkingConfig"]["thinkingBudget"], True)
        assert_valid_provider_payload(self, payload, provider, secret=secret)
        return meta

    def test_provider_contract_matrix(self):
        secret = "sk-" + "proj-ContractMatrixMock0123456789ABCDEFGHIJKLMN"
        for provider in ("openai", "anthropic", "responses", "gemini"):
            for lang_text in ("Check status please", "Проверь статус, пожалуйста 🚀"):
                for malformed in (False, True):
                    with self.subTest(provider=provider, lang=lang_text[:8], malformed=malformed):
                        self._run_pipeline(provider, lang_text, malformed, secret)

    def test_fuzz_100_seeds_anthropic_and_openai_invariants(self):
        rng = random.Random(20261226)
        for seed in range(100):
            provider = "anthropic" if seed % 2 == 0 else "openai"
            tools = _make_tool_list(provider, rng, count=rng.randint(1, 5))
            sys_text = "Prefix rules. " * rng.randint(120, 260)
            msgs = [{"role": "system", "content": sys_text}]
            if rng.random() < 0.5:
                msgs.append({"role": "user", "content": "The current local time is: 2026-12-26T12:00:00Z"})
            else:
                msgs.append({"role": "user", "content": "```\nThe current local time is: keep\n```\nCheck"})
            for turn in range(rng.randint(1, 3)):
                cid = f"c_{seed}_{turn}"
                if provider == "anthropic":
                    msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": cid, "name": "t_0", "input": {"mode": "fast"}}]})
                    msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": cid, "is_error": rng.random() < 0.3, "content": rng.choice(["ok", '{"error": null}', "Error: boom"])}]})
                else:
                    msgs.append({"role": "assistant", "tool_calls": [{"id": cid, "type": "function", "function": {"name": "t_0", "arguments": '{"mode":"fast"}'}}]})
                    msgs.append({"role": "tool", "tool_call_id": cid, "content": rng.choice(["ok", '{"error": null}', "Error: boom"])})
            ctools, _ = tool_compressor.compress_wire_tools(tools, record_metrics=False)
            msgs, _ = ingress_compactor.compact_ingress_tool_results(msgs, record_metrics=False)
            msgs, _ = loop_breaker.detect_and_nudge_loop(msgs)
            norm1, meta1 = PromptCacheNormalizer.normalize_messages(msgs, provider=provider, tools=ctools, cache_ttl=rng.choice(["5m", "1h"]))
            norm2, meta2 = PromptCacheNormalizer.normalize_messages(msgs + [{"role": "user", "content": "follow up"}], provider=provider, tools=ctools, cache_ttl="1h")
            self.assertEqual(meta1["prefix_hash"], meta2["prefix_hash"], f"prefix drift seed={seed}")
            assert_valid_provider_payload(self, {"messages": norm1, "tools": meta1.get("normalized_tools") or ctools}, provider)
            assert_valid_provider_payload(self, {"messages": norm2, "tools": meta2.get("normalized_tools") or ctools}, provider)

    def test_multi_session_and_workspace_cache_isolation(self):
        tracker = MetricsTracker(db_path=os.path.join(self.data, "metrics.db"))
        ws_a = os.path.join(self.tmp, "ws_a")
        ws_b = os.path.join(self.tmp, "ws_b")
        os.makedirs(ws_a, exist_ok=True)
        os.makedirs(ws_b, exist_ok=True)
        file_a = os.path.join(ws_a, "app.py")
        file_b = os.path.join(ws_b, "app.py")
        with open(file_a, "w", encoding="utf-8") as fh:
            fh.write("VALUE = 'A'\n")
        with open(file_b, "w", encoding="utf-8") as fh:
            fh.write("VALUE = 'B'\n")

        self.assertIsNone(protocol._check_query_delta("sess_1", "scoped_search", "q1", 0, "x" * 900))
        self.assertIsNone(protocol._check_query_delta("sess_2", "scoped_search", "q1", 0, "x" * 900))
        self.assertIsNotNone(protocol._check_query_delta("sess_1", "scoped_search", "q1", 0, "x" * 900))

        self.assertTrue(read_baseline.store("sess_1", file_a, "VALUE = 'A'\n", tracker=tracker))
        self.assertTrue(read_baseline.store("sess_2", file_b, "VALUE = 'B'\n", tracker=tracker))
        self.assertEqual(read_baseline.get("sess_1", file_a, tracker=tracker)["content"], "VALUE = 'A'\n")
        self.assertIsNone(read_baseline.get("sess_1", file_b, tracker=tracker))

        agent_firewall.AgentFirewall.record_cache("sess_1", file_a, "VALUE = 'A'\n" * 10, symbol="", tracker=tracker)
        hit_b, _val_b, _ = agent_firewall.AgentFirewall.check_cache("sess_2", file_b, symbol="", tracker=tracker, allow_pointer=True)
        self.assertFalse(hit_b)
        hit_a2, val_a2, _ = agent_firewall.AgentFirewall.check_cache("sess_2", file_a, symbol="", tracker=tracker, allow_pointer=True)
        self.assertTrue(hit_a2)
        self.assertNotIn("Pointer Hit", val_a2 or "")

        host_session.record_tool_call("conv_1", ws_a, "antigravity", "smart_read_file", {"path": "app.py"})
        host_session.record_tool_call("conv_2", ws_b, "antigravity", "smart_read_file", {"path": "app.py"})
        c_amb, exact_amb, reason_amb = host_session.resolve_conversation_details("smart_read_file", {"path": "app.py"}, workspace=ws_a, consume=True)
        self.assertEqual((c_amb, exact_amb, reason_amb), ("", False, "ambiguous_tool_marker"))
        host_session.record_tool_call("conv_1", ws_a, "antigravity", "smart_read_file", {"path": "a.py"})
        host_session.record_tool_call("conv_2", ws_b, "antigravity", "smart_read_file", {"path": "b.py"})
        c1, exact1, _ = host_session.resolve_conversation_details("smart_read_file", {"path": "a.py"}, workspace=ws_a, consume=True)
        c2, exact2, _ = host_session.resolve_conversation_details("smart_read_file", {"path": "b.py"}, workspace=ws_b, consume=True)
        self.assertEqual((c1, exact1), ("conv_1", True))
        self.assertEqual((c2, exact2), ("conv_2", True))

    def test_gateway_fault_injection_stderr_timeout_crash_and_cleanup(self):
        script = os.path.join(self.tmp, "fault_child.py")
        marker = os.path.join(self.tmp, "crashed.flag")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(_FAULT_CHILD)
        gw = MCPGateway(
            servers={"fault": {"command": sys.executable, "args": [script], "timeout": 0.5}},
            catalog={"fault": [{"name": "ping", "description": "p", "inputSchema": {"type": "object"}}]},
        )
        try:
            r1 = gw.mux.call_tool("fault", "ping", {"echo": "ok"})
            self.assertEqual(json.loads(r1["content"][0]["text"])["echo"], "ok")
            with self.assertRaises(TimeoutError):
                gw._invoke_child("fault", "ping", {"sleep_s": 2.0})
            self.assertFalse(gw.child_is_running("fault"))
            with self.assertRaises(RuntimeError):
                gw._invoke_child("fault", "ping", {"crash_once": True, "marker": marker})
            self.assertFalse(gw.child_is_running("fault"))
            r2 = gw.mux.call_tool("fault", "ping", {"echo": "respawned"})
            self.assertEqual(json.loads(r2["content"][0]["text"])["echo"], "respawned")
        finally:
            gw.close()
        self.assertFalse(gw.child_is_running("fault"))


if __name__ == "__main__":
    unittest.main()
