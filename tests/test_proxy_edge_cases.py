"""Comprehensive offline edge-case & fuzz/property tests for TokenSafe Proxy."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.cache_normalizer import PromptCacheNormalizer
from tokensafe.proxy_pkg import governor, ingress_compactor, loop_breaker, streaming, tool_compressor
from tokensafe.secret_redactor import SecretRedactor


def _build_synthetic_secret(prefix: str, body: str) -> str:
    return prefix + body


def _make_large_json_text(n: int = 40) -> str:
    rows = [
        {"id": i, "name": f"service-item-{i}", "status": "active" if i % 2 == 0 else "pending", "region": "eu-central-1", "owner": f"team-{i % 5}"}
        for i in range(n)
    ]
    return json.dumps(rows, ensure_ascii=False)


class ToolCompressorEdgeTests(unittest.TestCase):
    def setUp(self):
        tool_compressor.reset_tool_compressor_cache()

    def test_preserves_literal_values_and_schema_map_keys(self):
        tool = {
            "type": "function",
            "function": {
                "name": "complex_contract",
                "description": "Primary contract description. " + ("Verbose essay. " * 20) + "\nExamples:\n- old example",
                "parameters": {
                    "type": "object",
                    "examples": [{"drop_me": True}],
                    "$comment": "drop me too",
                    "properties": {
                        "examples": {"type": "array", "items": {"type": "string"}, "description": "Optional parameter."},
                        "description": {"type": "string", "title": "description"},
                        "mode": {"type": "string", "enum": ["examples", "description", "strict"], "default": {"examples": [1, 2], "description": "keep me", "title": "keep"}},
                        "fixed": {"const": {"examples": "keep", "$comment": "keep"}},
                        "nested": {"$ref": "#/$defs/examples"},
                    },
                    "$defs": {
                        "examples": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "count": {"type": "integer", "default": 3},
                            },
                            "required": ["title"],
                        }
                    },
                    "patternProperties": {
                        "examples": {"type": "string", "description": "Keep patternProperties key named examples."},
                    },
                    "dependentSchemas": {
                        "description": {"required": ["mode"]},
                    },
                },
            },
        }
        out, stats = tool_compressor.compress_wire_tools([tool], record_metrics=False)
        self.assertTrue(stats["applied"])
        params = out[0]["function"]["parameters"]
        self.assertNotIn("examples", params)
        self.assertNotIn("$comment", params)
        self.assertIn("examples", params["properties"])
        self.assertIn("description", params["properties"])
        self.assertEqual(params["properties"]["mode"]["default"], {"examples": [1, 2], "description": "keep me", "title": "keep"})
        self.assertEqual(params["properties"]["fixed"]["const"], {"examples": "keep", "$comment": "keep"})
        self.assertIn("examples", params["$defs"])
        self.assertIn("examples", params["patternProperties"])
        self.assertIn("description", params["dependentSchemas"])
        self.assertEqual(params["properties"]["nested"]["$ref"], "#/$defs/examples")

    def test_dedup_last_tool_preserves_cache_control(self):
        tools = [
            {"name": "alpha", "description": "first alpha", "input_schema": {"type": "object", "properties": {"a": {"type": "string"}}}},
            {"name": "beta", "description": "first beta", "input_schema": {"type": "object", "properties": {"b": {"type": "string"}}}},
            {"name": "alpha", "description": "dup alpha", "input_schema": {"type": "object", "properties": {}}, "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        ]
        out, stats = tool_compressor.compress_wire_tools(tools, record_metrics=False)
        self.assertEqual(stats["deduped"], 1)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[-1].get("cache_control"), {"type": "ephemeral", "ttl": "1h"})

    def test_fuzz_50_seeded_schemas_deterministic_and_idempotent(self):
        rng = random.Random(20261226)
        for seed_idx in range(50):
            props = {}
            for p_i in range(rng.randint(2, 6)):
                pname = rng.choice(["examples", "description", "title", f"field_{p_i}"])
                props[pname] = {
                    "type": "string",
                    "description": ("Very detailed parameter documentation. " * rng.randint(2, 6)),
                    "enum": [f"v{j}" for j in range(rng.randint(1, 3))],
                    "default": {"examples": [seed_idx], "$comment": "literal"},
                }
            tool = {
                "type": "function",
                "strict": True,
                "function": {
                    "name": f"fuzz_tool_{seed_idx}",
                    "description": "Does work. " * 15,
                    "parameters": {
                        "type": "object",
                        "properties": props,
                        "$defs": {"examples": {"type": "object", "properties": {"k": {"type": "string"}}}},
                        "anyOf": [{"required": list(props.keys())[:1]}, {"required": list(props.keys())[-1:]}],
                        "oneOf": [{"additionalProperties": False}],
                    },
                },
            }
            out1, _ = tool_compressor.compress_wire_tools([tool], record_metrics=False)
            out2, _ = tool_compressor.compress_wire_tools([tool], record_metrics=False)
            out3, _ = tool_compressor.compress_wire_tools(out1, record_metrics=False)
            self.assertEqual(json.dumps(out1, sort_keys=True), json.dumps(out2, sort_keys=True))
            self.assertEqual(json.dumps(out1, sort_keys=True), json.dumps(out3, sort_keys=True))
            p1 = out1[0]["function"]["parameters"]
            self.assertEqual(p1["anyOf"], tool["function"]["parameters"]["anyOf"])
            self.assertEqual(p1["oneOf"], tool["function"]["parameters"]["oneOf"])
            self.assertIn("examples", p1["$defs"])
            for k, v in props.items():
                self.assertEqual(p1["properties"][k]["default"], v["default"])
                self.assertEqual(p1["properties"][k]["enum"], v["enum"])


class LoopBreakerAndIngressEdgeTests(unittest.TestCase):
    def setUp(self):
        ingress_compactor.reset_ingress_cache()
        self.tmp = tempfile.mkdtemp(prefix="ts_loop_edge_")
        self._env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.tmp, "TOKENSAFE_TESTS": "1"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_loop_breaker_resets_on_real_user_turn_and_ignores_benign_errors(self):
        msgs = [
            {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "smart_read_file", "arguments": '{"path":"a.py"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": '{"error": null, "errors": [], "summary": "12 passed, 0 failed"}'},
            {"role": "user", "content": "now try again after my edit"},
            {"role": "assistant", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "smart_read_file", "arguments": '{"path":"a.py"}'}}]},
            {"role": "tool", "tool_call_id": "c2", "content": "Error: none"},
        ]
        _, stats = loop_breaker.detect_and_nudge_loop(msgs)
        self.assertFalse(stats["nudged"], stats)

        benign_3 = [
            {"role": "assistant", "tool_calls": [{"id": "e1", "type": "function", "function": {"name": "run_tests", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "e1", "content": '{"error": null, "errors": [], "status": "ok"}'},
            {"role": "assistant", "tool_calls": [{"id": "e2", "type": "function", "function": {"name": "run_tests", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "e2", "content": "All checks: 0 errors, 0 failed"},
            {"role": "assistant", "tool_calls": [{"id": "e3", "type": "function", "function": {"name": "run_tests", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "e3", "content": "Error: none"},
        ]
        _, stats_b = loop_breaker.detect_and_nudge_loop(benign_3)
        self.assertFalse(stats_b["nudged"], stats_b)

    def test_loop_breaker_pagination_and_oumv_mutate_skipped(self):
        paginated = [
            {"role": "assistant", "tool_calls": [{"id": "p1", "type": "function", "function": {"name": "smart_read_file", "arguments": '{"path":"a.py","start_line":1,"end_line":50}'}}]},
            {"role": "tool", "tool_call_id": "p1", "content": "lines 1-50"},
            {"role": "assistant", "tool_calls": [{"id": "p2", "type": "function", "function": {"name": "smart_read_file", "arguments": '{"path":"a.py","start_line":51,"end_line":100}'}}]},
            {"role": "tool", "tool_call_id": "p2", "content": "lines 51-100"},
        ]
        self.assertFalse(loop_breaker.detect_and_nudge_loop(paginated)[1]["nudged"])
        oumv_mut = [
            {"role": "assistant", "tool_calls": [{"id": "o1", "type": "function", "function": {"name": "oumv", "arguments": '{"action":"mutate","target":"x"}'}}]},
            {"role": "tool", "tool_call_id": "o1", "content": "ok"},
            {"role": "assistant", "tool_calls": [{"id": "o2", "type": "function", "function": {"name": "oumv", "arguments": '{"action":"mutate","target":"x"}'}}]},
            {"role": "tool", "tool_call_id": "o2", "content": "ok"},
        ]
        self.assertFalse(loop_breaker.detect_and_nudge_loop(oumv_mut)[1]["nudged"])

    def test_loop_breaker_anthropic_duplicate_read_and_3x_is_error(self):
        dup = [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "read_file", "input": {"path": "x.py"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "data"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tu2", "name": "read_file", "input": {"path": "x.py"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu2", "content": "data"}]},
        ]
        dup, s1 = loop_breaker.detect_and_nudge_loop(dup)
        self.assertTrue(s1["nudged"])
        self.assertEqual(s1["kind"], "duplicate_read")
        self.assertIn(loop_breaker.LOOP_MARKER, dup[-1]["content"][0]["content"])

        errs = [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "e1", "name": "bash", "input": {"cmd": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "e1", "is_error": True, "content": "boom timeout"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "e2", "name": "bash", "input": {"cmd": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "e2", "is_error": True, "content": "boom timeout"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "e3", "name": "bash", "input": {"cmd": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "e3", "is_error": True, "content": "boom timeout"}]},
        ]
        errs, s2 = loop_breaker.detect_and_nudge_loop(errs)
        self.assertTrue(s2["nudged"])
        self.assertEqual(s2["kind"], "repeated_error")
        self.assertIn(loop_breaker.LOOP_MARKER, errs[-1]["content"][0]["content"])

    def test_ingress_compactor_anthropic_and_frozen_from_and_image_preserved(self):
        big_json = _make_large_json_text(60)
        img_blk = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
        msgs_frozen = [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "list_items", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": [{"type": "text", "text": big_json}, img_blk]}]},
        ]
        _, st_miss = ingress_compactor.compact_ingress_tool_results(msgs_frozen, frozen_from=2, record_metrics=False)
        self.assertEqual(st_miss["compacted"], 0)
        self.assertEqual(msgs_frozen[1]["content"][0]["content"][0]["text"], big_json)

        msgs_live = [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "list_items", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": [{"type": "text", "text": big_json}, img_blk]}]},
        ]
        _, st_hit = ingress_compactor.compact_ingress_tool_results(msgs_live, record_metrics=False)
        self.assertEqual(st_hit["compacted"], 1, st_hit)
        blocks = msgs_live[1]["content"][0]["content"]
        self.assertEqual(blocks[1], img_blk)
        compacted_val = blocks[0]["text"]

        # Replay inside frozen_from must substitute identical compacted bytes
        _, st_rep = ingress_compactor.compact_ingress_tool_results(msgs_frozen, frozen_from=2, record_metrics=False)
        self.assertEqual(st_rep["replayed"], 1)
        self.assertEqual(msgs_frozen[1]["content"][0]["content"][0]["text"], compacted_val)


class CacheStreamingGovernorRedactionEdgeTests(unittest.TestCase):
    def test_cache_normalizer_monotonic_ttl_and_non_empty_history_and_fences(self):
        big_sys = "System instructions for caching verification across turns. " * 260
        tools = [
            {"name": "t1", "description": "d", "input_schema": {"type": "object"}, "cache_control": {"type": "ephemeral"}},
            {"name": "t2", "description": "d", "input_schema": {"type": "object"}},
        ]
        msgs = [
            {"role": "system", "content": big_sys},
            {"role": "user", "content": "The current local time is: 2026-12-26T10:00:00Z"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "```\nThe current local time is: keep-in-fence\n```\nfollow up"},
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "latest"},
        ]
        norm, meta = PromptCacheNormalizer.normalize_messages(msgs, provider="anthropic", tools=tools, cache_ttl="1h")
        ntools = meta["normalized_tools"]
        self.assertNotEqual(ntools[-1]["cache_control"].get("ttl"), "1h")
        sys_cc = norm[0]["content"][-1]["cache_control"]
        self.assertNotEqual(sys_cc.get("ttl"), "1h")
        self.assertTrue(norm[1]["content"].strip())
        self.assertIn("keep-in-fence", norm[3]["content"])
        total_cc = sum(1 for t in ntools if "cache_control" in t) + sum(
            1 for m in norm if isinstance(m.get("content"), list) for b in m["content"] if isinstance(b, dict) and "cache_control" in b
        )
        self.assertLessEqual(total_cc, 4)

    def test_streaming_fuzz_interleaved_utf8_and_eof_after_tool_calls(self):
        rng = random.Random(42)
        sse_lines = [
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c0","function":{"name":"read_file","arguments":"{\\"p\\":\\"\\u041f"}}]}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":1,"id":"c1","function":{"name":"grep","arguments":"{\\"q\\":\\"' + "🚀привет".encode("utf-8") + b'"}}]}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\u0440\\"}"}}]}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":1,"function":{"arguments":"}"}}]}}]}\n\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n',
        ]
        raw_stream = b"".join(sse_lines)
        for _ in range(20):
            tr = streaming._OpenAISSEToAnthropicTranslator(model="deepseek-chat")
            tr_resp = streaming._OpenAISSEToResponsesTranslator(model="gpt-test")
            out = b""
            out_r = b""
            pos = 0
            while pos < len(raw_stream):
                step = rng.randint(1, 7)
                part = raw_stream[pos : pos + step]
                pos += step
                out += tr.feed(part)
                out_r += tr_resp.feed(part)
            out += tr.flush()
            out_r += tr_resp.flush()
            events = []
            for blk in out.decode("utf-8").split("\n\n"):
                if "data:" in blk:
                    ev_line = next((l[6:].strip() for l in blk.splitlines() if l.startswith("event:")), "")
                    dt_line = next((l[5:].strip() for l in blk.splitlines() if l.startswith("data:")), "{}")
                    events.append((ev_line, json.loads(dt_line)))
            deltas = [d for e, d in events if e == "message_delta"]
            stops = [d for e, d in events if e == "message_stop"]
            self.assertEqual(len(deltas), 1, deltas)
            self.assertEqual(deltas[0]["delta"]["stop_reason"], "tool_use")
            self.assertEqual(len(stops), 1)
            closed = set()
            for e, d in events:
                if e == "content_block_stop":
                    closed.add(d["index"])
                elif e == "content_block_delta":
                    self.assertNotIn(d["index"], closed, events)
            self.assertIn(b"response.completed", out_r)

        anth_sse = (
            b'event: message_start\ndata: {"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":10}}}\n\n'
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"' + "Привет 🚀".encode("utf-8") + b'"}}\n\n'
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )
        atr = streaming._AnthropicSSETranslator(model="claude-x")
        aout = b""
        p = 0
        while p < len(anth_sse):
            s = rng.randint(1, 5)
            aout += atr.feed(anth_sse[p : p + s])
            p += s
        aout += atr.flush()
        self.assertIn("Привет 🚀", aout.decode("utf-8"))

    def test_governor_budget_clamp_keeps_max_tokens_above_budget_and_ignores_bool(self):
        payload = {"model": "claude-3-7-sonnet", "thinking": {"type": "enabled", "budget_tokens": 8000}, "max_tokens": 2048}
        msgs = [{"role": "user", "content": "hi"}, {"role": "tool", "content": "ok"}]
        governor._apply_effort_clamp(payload, msgs, "anthropic")
        self.assertGreater(payload["max_tokens"], payload["thinking"]["budget_tokens"])

        payload_bool = {"model": "claude-3-7-sonnet", "thinking": {"type": "enabled", "budget_tokens": True}, "max_tokens": 100}
        with patch.dict(os.environ, {"TOKENSAFE_EFFORT_CLAMP": "strict"}):
            governor._apply_effort_clamp(payload_bool, msgs, "anthropic")
        self.assertIs(payload_bool["thinking"]["budget_tokens"], True)

    def test_redaction_json_escaped_tools_pem_and_responses_input(self):
        fake_sk = _build_synthetic_secret("sk-", "proj-AbCdEf1234567890GhIjKlMnOpQrStUvWxYz1234")
        pem = _build_synthetic_secret("-----BEGIN RSA ", "PRIVATE KEY-----\nMIIEowIBAAKCAQEAtestkeymaterial\n-----END RSA PRIVATE KEY-----")
        payload = {
            "messages": [{"role": "user", "content": json.dumps({"token": fake_sk, "key": pem})}],
            "tools": [{"name": "t", "description": f"example {fake_sk}"}],
            "input": [{"role": "user", "content": f"leak {fake_sk}"}],
        }
        count, _types = SecretRedactor.redact_payload_report(payload)
        self.assertGreater(count, 0)
        dumped = json.dumps(payload)
        self.assertNotIn(fake_sk, dumped)
        self.assertNotIn("MIIEowIBAAKCAQEAtestkeymaterial", dumped)
        self.assertIn("REDACTED_PRIVATE_KEY_MOCK_ANCHOR", dumped)
