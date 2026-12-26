"""Branch coverage tests for proxy_pkg/governor.py and proxy_pkg/streaming.py."""

import json
import os
import queue
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tokensafe.proxy_pkg import governor, streaming


class GovernorBranchTests(unittest.TestCase):
    def setUp(self):
        governor.clear_fast_model_blacklist()
        self.addCleanup(governor.clear_fast_model_blacklist)

    def test_bound_cache_state_evicts_oldest_entries(self):
        state_map = {
            "_CACHE_STATE_MAX_KEYS": 2,
            "_SESSION_CACHE_WARM": {"k1": 1, "k2": 2, "k3": 3},
            "_COLD_CACHE_PENDING": {"k1": 1, "k2": 2, "k3": 3},
            "_FROZEN_FROM": {"k1": 1, "k2": 2, "k3": 3},
            "_SESSION_LAST_TS": {"k1": 1, "k2": 2, "k3": 3},
            "_SESSION_TTL_1H": {"k1": 1, "k2": 2, "k3": 3},
        }
        with patch.object(governor, "fget", side_effect=lambda name, default=None: state_map.get(name, default)):
            governor._bound_cache_state()
        for key in (
            "_SESSION_CACHE_WARM",
            "_COLD_CACHE_PENDING",
            "_FROZEN_FROM",
            "_SESSION_LAST_TS",
            "_SESSION_TTL_1H",
        ):
            self.assertEqual(list(state_map[key].keys()), ["k2", "k3"])

    def test_apply_effort_clamp_opt_out_and_providers(self):
        with patch.dict(os.environ, {"TOKENSAFE_EFFORT_CLAMP": "0"}):
            self.assertIsNone(governor._apply_effort_clamp({}, [{"role": "user", "content": "hi"}], "openai"))

        with patch.dict(os.environ, {"TOKENSAFE_EFFORT_CLAMP": "1"}):
            # Multimodal list user content + deep reasoning keyword returns None
            deep_msgs = [{"role": "user", "content": [{"type": "text", "text": "Please design the architecture"}]}]
            self.assertIsNone(governor._apply_effort_clamp({"model": "claude-sonnet-4-5"}, deep_msgs, "anthropic"))

            # Tool error never clamped
            err_msgs = [
                {"role": "user", "content": "check file"},
                {"role": "tool", "content": "Traceback (most recent call last): ValueError"},
            ]
            self.assertIsNone(governor._apply_effort_clamp({"model": "gpt-5"}, err_msgs, "openai"))

            # Gemini thinkingConfig budget clamping
            gem_payload = {"generationConfig": {"thinkingConfig": {"thinkingBudget": 8192}}}
            self.assertEqual(governor._apply_effort_clamp(gem_payload, [{"role": "tool", "content": "ok"}], "gemini"), "low")
            self.assertEqual(gem_payload["generationConfig"]["thinkingConfig"]["thinkingBudget"], 512)

            # Gemini without thinkingConfig returns None
            self.assertIsNone(governor._apply_effort_clamp({}, [{"role": "user", "content": "hi"}], "gemini"))

            # Anthropic thinking budget + max_tokens adjustment + non-glm/claude model skip
            ant_payload = {
                "model": "claude-sonnet-4-5",
                "thinking": {"type": "enabled", "budget_tokens": 8000},
                "max_tokens": 2000,
                "output_config": {"effort": "high"},
            }
            self.assertEqual(
                governor._apply_effort_clamp(ant_payload, [{"role": "user", "content": "hi"}], "anthropic"),
                "medium",
            )
            self.assertEqual(ant_payload["thinking"]["budget_tokens"], 2048)
            self.assertEqual(ant_payload["max_tokens"], 3072)

            # Anthropic unrelated model without thinking/output_config returns None
            self.assertIsNone(
                governor._apply_effort_clamp({"model": "custom-other"}, [{"role": "user", "content": "hi"}], "anthropic")
            )

            # OpenAI reasoning_effort and Responses reasoning.effort
            oai_payload = {"reasoning_effort": "high"}
            self.assertEqual(governor._apply_effort_clamp(oai_payload, [{"role": "user", "content": "hi"}], "openai"), "medium")
            self.assertEqual(oai_payload["reasoning_effort"], "medium")

            resp_payload = {"reasoning": {"effort": "xhigh"}}
            self.assertEqual(governor._apply_effort_clamp(resp_payload, [{"role": "tool", "content": "ok"}], "openai"), "low")
            self.assertEqual(resp_payload["reasoning"]["effort"], "low")

        # Strict mode overrides low/medium effort
        with patch.dict(os.environ, {"TOKENSAFE_EFFORT_CLAMP": "strict"}):
            ant_strict = {"model": "claude-sonnet-4-5", "output_config": {"effort": "low"}}
            self.assertEqual(
                governor._apply_effort_clamp(ant_strict, [{"role": "user", "content": "hi"}], "anthropic"),
                "medium",
            )

    def test_fast_model_blacklist_and_candidates(self):
        governor.blacklist_fast_model("fp1", "gpt-4.1-mini")
        self.assertTrue(governor.is_fast_model_blacklisted("fp1", "gpt-4.1-mini"))
        self.assertFalse(governor.is_fast_model_blacklisted("fp2", "gpt-4.1-mini"))

        self.assertIsNone(governor._candidate_fast_model("gpt-4.1", "gpt-4.1"))
        self.assertEqual(governor._candidate_fast_model("gpt-4.1", "custom-fast"), "custom-fast")
        self.assertIsNone(governor._candidate_fast_model("gpt-4.1-mini"))
        self.assertIsNone(governor._candidate_fast_model("unknown-model"))
        self.assertEqual(governor._candidate_fast_model("deepseek-reasoner"), "deepseek-chat")

    def test_stream_usage_and_cache_obs_branches(self):
        with patch.dict(os.environ, {"TOKENSAFE_STREAM_USAGE_GENERIC": "0"}):
            self.assertNotIn("generic", governor._stream_usage_providers())

        self.assertFalse(governor._ensure_stream_usage({"stream": False}, "openai"))
        self.assertFalse(governor._ensure_stream_usage({"stream": True}, "anthropic"))
        with patch.dict(os.environ, {"TOKENSAFE_STREAM_USAGE": "0"}):
            self.assertFalse(governor._ensure_stream_usage({"stream": True}, "openai"))
        already = {"stream": True, "stream_options": {"include_usage": True}}
        self.assertFalse(governor._ensure_stream_usage(already, "openai"))
        fresh = {"stream": True}
        self.assertTrue(governor._ensure_stream_usage(fresh, "openai"))
        self.assertTrue(fresh["stream_options"]["include_usage"])

        tracker = MagicMock()
        obs_state = {"_last_cache_obs_ts": 0.0, "_CACHE_OBS_MIN_INTERVAL_S": 30.0}
        with patch.object(governor, "fget", side_effect=lambda name, default=None: obs_state.get(name, default)), \
             patch.object(governor, "fset", side_effect=lambda name, val: obs_state.__setitem__(name, val)):
            governor._record_cache_obs(tracker, "openai", [], 1000, 500, 0, model="glm-5.3", output_tokens=100)
            # Second immediate unmutated call is throttled
            governor._record_cache_obs(tracker, "openai", [], 1000, 500, 0, model="glm-5.3", output_tokens=100)
        self.assertEqual(tracker.record_event.call_count, 1)

        # Mutated call bypasses throttle; swallowed error path never raises
        tracker_bad = MagicMock()
        tracker_bad.record_event.side_effect = RuntimeError("db locked")
        governor._record_cache_obs(tracker_bad, "anthropic", ["tool_compress"], 1000, 200, 100, model="glm-5.3")


class StreamingBranchTests(unittest.TestCase):
    def test_event_broadcaster_subscribe_publish_full_and_unsubscribe(self):
        b = streaming.EventBroadcaster()
        q1 = b.subscribe()
        q2 = b.subscribe()
        for _ in range(50):
            q2.put_nowait("fill")
        b.publish("metric", {"ok": True})
        msg = q1.get_nowait()
        self.assertIn("event: metric", msg)
        # Full subscriber q2 was dropped automatically
        self.assertNotIn(q2, b._subscribers)
        b.unsubscribe(q1)
        self.assertNotIn(q1, b._subscribers)

    def test_openai_to_anthropic_translator_done_malformed_and_flush(self):
        tr = streaming._OpenAISSEToAnthropicTranslator(model="claude-sonnet-4-5")
        self.assertEqual(tr.feed(b""), b"")
        # Non-data line and malformed JSON ignored cleanly
        self.assertEqual(tr.feed(b": keepalive\ndata: {bad json\n\n"), b"")
        # Tool call + done
        chunk = json.dumps({
            "choices": [{
                "index": 0,
                "delta": {
                    "content": "hi",
                    "tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "read", "arguments": '{"p":'}}],
                },
                "finish_reason": None,
            }],
            "usage": {"completion_tokens": 7},
        }).encode("utf-8")
        out = tr.feed(b"data: " + chunk + b"\n\ndata: [DONE]\n\n")
        text = out.decode("utf-8")
        self.assertIn("message_start", text)
        self.assertIn("content_block_start", text)
        self.assertIn("message_delta", text)
        self.assertIn("message_stop", text)
        # Flush after done returns empty
        self.assertEqual(tr.flush(), b"")

        # Flush without any input emits valid start+delta+stop envelope
        empty_tr = streaming._OpenAISSEToAnthropicTranslator()
        flushed = empty_tr.flush().decode("utf-8")
        self.assertIn("message_start", flushed)
        self.assertIn("message_stop", flushed)

    def test_anthropic_to_openai_translator_tool_blocks_state_and_flush(self):
        tmp = tempfile.mkdtemp(prefix="ts_stream_state_")
        self.addCleanup(shutil.rmtree, tmp, True)
        with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": tmp}):
            tr = streaming._AnthropicSSETranslator(model="claude")
            self.assertEqual(tr.feed(b""), b"")
            sse = (
                "event: message_start\n"
                'data: {"message": {"model": "claude-opus-4-6", "usage": {"input_tokens": 12}}}\n\n'
                "event: content_block_start\n"
                'data: {"index": 0, "content_block": {"type": "tool_use", "id": "tu_1", "name": "search"}}\n\n'
                "event: content_block_delta\n"
                'data: {"index": 0, "delta": {"type": "input_json_delta", "partial_json": "{\\"q\\":\\"x\\"}"}}\n\n'
                "event: content_block_delta\n"
                'data: {"index": 1, "delta": {"type": "text_delta", "text": "done"}}\n\n'
                "event: message_delta\n"
                'data: {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}}\n\n'
                "data: {malformed\n\n"
            ).encode("utf-8")
            out = tr.feed(sse).decode("utf-8")
            self.assertIn("tu_1", out)
            self.assertIn("done", out)
            # Second state write for same model hits throttle branch
            tr._touch_proxy_model_state("claude-opus-4-6")
            self.assertTrue(os.path.isfile(os.path.join(tmp, "proxy_state.json")))
            # Flush emits [DONE] since no message_stop was sent
            flushed = tr.flush().decode("utf-8")
            self.assertIn("[DONE]", flushed)
            # Second flush is empty
            self.assertEqual(tr.flush(), b"")

    def test_openai_to_responses_and_chained_translator(self):
        tr = streaming._OpenAISSEToResponsesTranslator(model="gpt-5", response_id="resp_test")
        frames = [
            {"choices": [{"delta": {"content": "hello "}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t1", "function": {"name": "ls", "arguments": "{"}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "ls_dir", "arguments": "}"}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "length"}], "usage": {"prompt_tokens": 10, "completion_tokens": 4}},
        ]
        raw = b"".join(b"data: " + json.dumps(f).encode("utf-8") + b"\n\n" for f in frames)
        raw += b": comment\n\ndata: {bad\n\ndata: [DONE]\n\n"
        out = tr.feed(raw) + tr.flush()
        text = out.decode("utf-8")
        self.assertIn("response.output_text.delta", text)
        self.assertIn("response.function_call_arguments.done", text)
        self.assertIn('"status": "incomplete"', text)
        self.assertEqual(tr.flush(), b"")

        # Chained Anthropic -> OpenAI -> Responses
        chained = streaming._ChainedSSETranslator(
            streaming._AnthropicSSETranslator(model="claude"),
            streaming._OpenAISSEToResponsesTranslator(model="claude", response_id="resp_chain"),
        )
        anth_sse = (
            "event: message_start\n"
            'data: {"message": {"model": "claude-sonnet-4-5", "usage": {"input_tokens": 3}}}\n\n'
            "event: content_block_delta\n"
            'data: {"index": 0, "delta": {"type": "text_delta", "text": "chain"}}\n\n'
            "event: message_stop\n"
            "data: {}\n\n"
        ).encode("utf-8")
        cout = (chained.feed(anth_sse) + chained.flush()).decode("utf-8")
        self.assertIn("response.completed", cout)
        self.assertIn("chain", cout)


if __name__ == "__main__":
    unittest.main()
