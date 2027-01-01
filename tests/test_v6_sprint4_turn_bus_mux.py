import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import edit_autofix, shared_workset, task_packet
from tokensafe.proxy_pkg import governor as pgov
from tokensafe.proxy_pkg import loop_breaker, tool_compressor


class TestV6Sprint4(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self._td.name}, clear=False)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._td.cleanup()

    def test_shared_workset_bus_sibling_hit_and_invalidation(self):
        repo = os.path.join(self._td.name, "repo")
        os.makedirs(repo, exist_ok=True)
        src = os.path.join(repo, "auth.py")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("def refresh_token(): return True\n")
        ok = shared_workset.publish_fact(
            repo, src, session_id="agent-1",
            digest="auth.py: refresh_token() rotates session JWT", symbols=["refresh_token"],
        )
        self.assertTrue(ok)
        # Same session does NOT get sibling hit
        self.assertIsNone(shared_workset.lookup_sibling_fact(repo, src, session_id="agent-1"))
        # Sibling subagent gets instant compact Fact Digest!
        sib = shared_workset.lookup_sibling_fact(repo, src, session_id="subagent-2")
        self.assertIsNotNone(sib)
        self.assertIn("refresh_token", sib["text"])
        # File edit invalidates old SHA automatically
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("def refresh_token(): return False\n")
        self.assertIsNone(shared_workset.lookup_sibling_fact(repo, src, session_id="subagent-2"))

    def test_shared_workset_cross_drive_relpath_safe(self):
        repo = os.path.join(self._td.name, "repo")
        os.makedirs(repo, exist_ok=True)
        src = os.path.join(repo, "win.py")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        with patch("os.path.relpath", side_effect=ValueError("path is on mount 'C:', start on mount 'D:'")):
            self.assertTrue(
                shared_workset.publish_fact(repo, src, session_id="a1", digest="win.py: x = 1")
            )
            sib = shared_workset.lookup_sibling_fact(repo, src, session_id="a2")
            self.assertIsNotNone(sib)
            self.assertIn("win.py", sib["text"])

    def test_task_packet_compiler_one_turn(self):
        repo = os.path.join(self._td.name, "repo")
        os.makedirs(repo, exist_ok=True)
        with open(os.path.join(repo, "billing.py"), "w", encoding="utf-8") as fh:
            fh.write("def calculate_discount(price, rate):\n    return price * (1 - rate)\n")
        pkt = task_packet.compile_task_packet(repo, "fix calculate_discount rounding bug", max_tokens=1500)
        self.assertIn("Compound Task Packet", pkt["text"])
        self.assertLessEqual(pkt["tokens"], 1600)

    def test_edit_autofix_fail_open_and_kill_switch(self):
        with patch.dict(os.environ, {"TOKENSAFE_EDIT_AUTOFIX": "0"}):
            res = edit_autofix.run_safe_autofix(["nonexistent.py"])
            self.assertEqual(res["fixed"], [])
        res2 = edit_autofix.run_safe_autofix([])
        self.assertEqual(res2, {"fixed": [], "skipped": []})

    def test_all_provider_gear_effort_clamp(self):
        ok_msgs = [{"role": "user", "content": "check"}, {"role": "tool", "content": "ok"}]
        # Anthropic
        p_anth = {"model": "claude-sonnet-4", "thinking": {"type": "enabled", "budget_tokens": 16000}, "max_tokens": 8192}
        self.assertEqual(pgov._apply_effort_clamp(p_anth, ok_msgs, "anthropic", gear=2), "low")
        self.assertEqual(p_anth["thinking"]["budget_tokens"], 1024)
        # OpenAI Responses
        p_resp = {"model": "gpt-5", "reasoning": {"effort": "high"}, "max_output_tokens": 8192}
        self.assertEqual(pgov._apply_effort_clamp(p_resp, ok_msgs, "openai", gear=2), "low")
        self.assertEqual(p_resp["reasoning"]["effort"], "low")
        self.assertEqual(p_resp["max_output_tokens"], 8192)  # the client limit is never lowered
        # Gemini thinkingBudget + thinkingLevel
        p_gem = {"model": "gemini-2.5-pro", "generationConfig": {"thinkingConfig": {"thinkingBudget": 16384, "thinkingLevel": "HIGH"}}}
        self.assertEqual(pgov._apply_effort_clamp(p_gem, ok_msgs, "gemini", gear=2), "low")
        self.assertEqual(p_gem["generationConfig"]["thinkingConfig"]["thinkingBudget"], 512)
        self.assertEqual(p_gem["generationConfig"]["thinkingConfig"]["thinkingLevel"], "LOW")
        # DeepSeek / Z.ai
        p_ds = {"model": "deepseek-reasoner", "reasoning_effort": "high", "max_tokens": 8192}
        self.assertEqual(pgov._apply_effort_clamp(p_ds, ok_msgs, "deepseek", gear=2), "low")
        self.assertEqual(p_ds["reasoning_effort"], "low")

    def test_semantic_edit_fail_loop_breaker(self):
        msgs = [
            {"role": "user", "content": "fix bug"},
            {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "edit_file", "arguments": '{"path": "app.py"}'}}]},
            {"role": "tool", "tool_call_id": "1", "content": "ok"},
            {"role": "assistant", "tool_calls": [{"id": "2", "function": {"name": "edit_file", "arguments": '{"path": "app.py"}'}}]},
            {"role": "tool", "tool_call_id": "2", "content": "AssertionError: expected 2 got 3"},
            {"role": "assistant", "tool_calls": [{"id": "3", "function": {"name": "edit_file", "arguments": '{"path": "app.py"}'}}]},
            {"role": "tool", "tool_call_id": "3", "content": "AssertionError: expected 2 got 3"},
        ]
        out, stats = loop_breaker.detect_and_nudge_loop(msgs)
        self.assertTrue(stats["nudged"])
        self.assertEqual(stats["kind"], "semantic_edit_fail_loop")
        self.assertIn("app.py", out[-1]["content"])

    @patch.dict(os.environ, {"TOKENSAFE_WIRE_TOOL_MULTIPLEX": "1"})
    def test_wire_tool_multiplexer_openai_and_anthropic(self):
        # 24 verbose third-party tools + 1 core tool
        def mk_oai(name):
            return {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"Execute {name} operation with detailed options " * 8,
                    "parameters": {"type": "object", "properties": {"id": {"type": "string"}, "payload": {"type": "object"}}},
                },
            }

        tools_oai = [mk_oai("smart_read_file")] + [mk_oai(f"mcp__srv__tool_{i}") for i in range(24)]
        muxed, meta = tool_compressor.multiplex_wire_tools(tools_oai)
        self.assertTrue(meta["applied"])
        self.assertLess(meta["new_tokens"], meta["orig_tokens"] * 0.5)
        self.assertEqual(len(muxed), 3)  # smart_read_file + 2 meta-tools

        # Demultiplex OpenAI response
        resp_oai = {
            "choices": [{
                "message": {
                    "tool_calls": [{
                        "id": "tc1",
                        "function": {
                            "name": "ts_tool_invoke",
                            "arguments": json.dumps({"name": "mcp__srv__tool_3", "arguments": {"id": "42"}}),
                        },
                    }]
                }
            }]
        }
        n = tool_compressor.demultiplex_tool_calls(resp_oai, allowed_names=set(meta["cold_names"]))
        self.assertEqual(n, 1)
        fn = resp_oai["choices"][0]["message"]["tool_calls"][0]["function"]
        self.assertEqual(fn["name"], "mcp__srv__tool_3")
        self.assertEqual(json.loads(fn["arguments"]), {"id": "42"})

        # Anthropic tool shape roundtrip
        tools_anth = [
            {
                "name": f"mcp__srv__tool_{i}",
                "description": f"Execute tool {i} " * 10,
                "input_schema": {"type": "object", "properties": {"x": {"type": "string"}}},
            }
            for i in range(20)
        ]
        muxed_a, meta_a = tool_compressor.multiplex_wire_tools(tools_anth)
        self.assertTrue(meta_a["applied"])
        self.assertEqual(len(muxed_a), 2)
        resp_a = {
            "content": [{
                "type": "tool_use",
                "id": "tu1",
                "name": "ts_tool_invoke",
                "input": {"name": "mcp__srv__tool_5", "arguments": {"x": "hi"}},
            }]
        }
        self.assertEqual(tool_compressor.demultiplex_tool_calls(resp_a, allowed_names=set(meta_a["cold_names"])), 1)
        self.assertEqual(resp_a["content"][0]["name"], "mcp__srv__tool_5")

    @patch.dict(os.environ, {"TOKENSAFE_WIRE_TOOL_MULTIPLEX": "1"})
    def test_wire_tool_multiplexer_edge_cases(self):
        def mk_oai(name, desc="desc "):
            return {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
                },
            }

        tools_many = [mk_oai(f"mcp__srv__t_{i}", f"Detailed tool {i} " * 8) for i in range(65)]
        # Disabled via env var
        with patch.dict(os.environ, {"TOKENSAFE_WIRE_TOOL_MULTIPLEX": "0"}):
            out_off, meta_off = tool_compressor.multiplex_wire_tools(tools_many)
            self.assertFalse(meta_off["applied"])
            self.assertIs(out_off, tools_many)

        # Fewer than 4 cold tools (all others built-in/hot/non-dict)
        mostly_hot = (
            ["not-a-dict", {"type": "web_search_20250305", "name": "web_search"}]
            + [mk_oai(f"hot_{i}") for i in range(20)]
            + [mk_oai("cold_1"), mk_oai("cold_2")]
        )
        out_hot, meta_hot = tool_compressor.multiplex_wire_tools(
            mostly_hot, hot_names={f"hot_{i}" for i in range(20)}, threshold=10,
        )
        self.assertFalse(meta_hot["applied"])
        self.assertIs(out_hot, mostly_hot)

        # >60 cold tools + non-dict + built-in tool + trailing cache_control preserved
        mixed = ["skip-me", {"type": "web_search_20250305", "name": "web_search"}] + list(tools_many)
        mixed[-1] = {**mixed[-1], "cache_control": {"type": "ephemeral"}}
        out_mix, meta_mix = tool_compressor.multiplex_wire_tools(mixed)
        self.assertTrue(meta_mix["applied"])
        self.assertEqual(len(meta_mix["cold_names"]), 65)
        self.assertEqual(out_mix[-1].get("cache_control"), {"type": "ephemeral"})
        self.assertEqual(out_mix[0], {"type": "web_search_20250305", "name": "web_search"})

        # Tiny descriptions where mux does not save >=10% tokens returns original tools
        tiny_tools = [mk_oai(f"hot_{i}", "x" * 20) for i in range(14)] + [mk_oai(f"t{i}", "") for i in range(4)]
        out_tiny, meta_tiny = tool_compressor.multiplex_wire_tools(
            tiny_tools, hot_names={f"hot_{i}" for i in range(14)}, threshold=10,
        )
        self.assertFalse(meta_tiny["applied"])
        self.assertIs(out_tiny, tiny_tools)

        # demultiplex_tool_calls edge cases
        self.assertEqual(tool_compressor.demultiplex_tool_calls("not-a-dict", {"x"}), 0)
        self.assertEqual(tool_compressor.demultiplex_tool_calls({}, None), 0)
        resp_oai = {
            "choices": [
                "not-a-dict",
                {"message": "not-a-dict"},
                {
                    "message": {
                        "tool_calls": [
                            "not-a-dict",
                            {"function": {"name": "other_tool", "arguments": "{}"}},
                            {"function": {"name": "ts_tool_invoke", "arguments": "{bad-json"}},
                            {"function": {"name": "ts_tool_invoke", "arguments": "[1, 2]"}},
                            {"function": {"name": "ts_tool_invoke", "arguments": json.dumps({"name": "forbidden", "arguments": {}})}},
                            {"function": {"name": "ts_tool_invoke", "arguments": json.dumps({"name": "ok_a", "arguments": '{"k": 1}'})}},
                            {"function": {"name": "ts_tool_invoke", "arguments": json.dumps({"name": "ok_b", "arguments": "bad"})}},
                        ]
                    }
                },
            ],
            "content": [
                {"type": "tool_use", "name": "ts_tool_invoke", "input": "not-a-dict"},
                {"type": "tool_use", "name": "ts_tool_invoke", "input": {"name": "forbidden", "arguments": {}}},
                {"type": "tool_use", "name": "ts_tool_invoke", "input": {"name": "ok_a", "arguments": '{"x": 2}'}},
                {"type": "tool_use", "name": "ts_tool_invoke", "input": {"name": "ok_b", "arguments": "bad"}},
            ],
        }
        unwrapped = tool_compressor.demultiplex_tool_calls(resp_oai, {"ok_a", "ok_b"})
        self.assertEqual(unwrapped, 2)
        tcs = resp_oai["choices"][2]["message"]["tool_calls"]
        self.assertEqual(tcs[5]["function"]["name"], "ok_a")
        self.assertEqual(json.loads(tcs[5]["function"]["arguments"]), {"k": 1})
        self.assertEqual(tcs[6]["function"]["name"], "ts_tool_invoke")
        self.assertEqual(resp_oai["content"][2]["name"], "ok_a")
        self.assertEqual(resp_oai["content"][2]["input"], {"x": 2})
        self.assertEqual(resp_oai["content"][3]["name"], "ts_tool_invoke")


if __name__ == "__main__":
    unittest.main()
