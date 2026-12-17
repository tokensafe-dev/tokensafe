"""Incremental output-usage ledger tests (no network, no real host needed)."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.metrics import MetricsTracker
from tokensafe.usage_ledger import update_from_transcript


def _zcode_line(output=100, input_tokens=1000, cache=500, text="hello", reasoning="", tools=1, cache_write=0):
    usage = {
        "inputTokens": input_tokens,
        "cacheReadTokens": cache,
        "outputTokens": output,
    }
    if cache_write:
        usage["cacheWriteTokens"] = cache_write
    return json.dumps(
        {
            "request": {"model": "deepseek-flash"},
            "response": {
                "model": "deepseek-flash",
                "text": text,
                "reasoningText": reasoning,
                "toolCalls": [{"id": str(i)} for i in range(tools)],
                "usage": usage,
            },
        }
    )


def _claude_line(output=50, input_tokens=10, cache=100, text="", thinking="", tools=1):
    return json.dumps(
        {
            "message": {
                "model": "claude-sonnet",
                "usage": {
                    "input_tokens": input_tokens,
                    "cache_read_input_tokens": cache,
                    "output_tokens": output,
                },
                "content": [
                    {"type": "thinking", "thinking": thinking},
                    {"type": "text", "text": text},
                    *[{"type": "tool_use", "id": str(i), "name": "x"} for i in range(tools)],
                ],
            }
        }
    )


class TestUsageLedger(unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp(prefix="tokensafe_usage_")
        # MetricsTracker prefers TOKENSAFE_DB_PATH over the data dir; a sibling
        # test that set it and has not cleaned up yet pointed this ledger at
        # another test's database (5 sessions instead of 1 under a shuffled
        # module order).
        self._prev_db_path = os.environ.pop("TOKENSAFE_DB_PATH", None)
        self.addCleanup(
            lambda: os.environ.__setitem__("TOKENSAFE_DB_PATH", self._prev_db_path)
            if self._prev_db_path is not None
            else None
        )
        self.env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data_dir})
        self.env.start()
        self.path = os.path.join(self.data_dir, "transcript.jsonl")

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def _append(self, *lines):
        with open(self.path, "a", encoding="utf-8") as handle:
            for line in lines:
                handle.write(line + "\n")

    def test_zcode_incremental_no_double_count(self):
        self._append(_zcode_line(output=100, tools=1), _zcode_line(output=200, tools=2))
        row = update_from_transcript(self.path, "zcode", "s1")
        self.assertIsNotNone(row)
        self.assertEqual(row["output_tokens"], 300)
        self.assertEqual(row["llm_turns"], 2)
        self.assertEqual(row["tool_calls"], 3)

        # Re-running with no new bytes must not add anything.
        self.assertIsNone(update_from_transcript(self.path, "zcode", "s1"))
        self.assertEqual(MetricsTracker().get_usage_session("s1")["output_tokens"], 300)
        self.assertEqual(MetricsTracker().get_usage_session("s1")["llm_turns"], 2)

        # Only the appended turn is counted.
        self._append(_zcode_line(output=50, tools=0))
        row3 = update_from_transcript(self.path, "zcode", "s1")
        self.assertEqual(row3["output_tokens"], 350)
        self.assertEqual(row3["llm_turns"], 3)
        self.assertEqual(row3["tool_calls"], 3)

    def test_claude_blocks_reasoning_and_tools(self):
        self._append(_claude_line(output=50, text="abc", thinking="12345", tools=2))
        row = update_from_transcript(self.path, "claude_code", "s2")
        self.assertEqual(row["output_tokens"], 50)
        self.assertEqual(row["visible_chars"], 3)
        self.assertEqual(row["reasoning_chars"], 5)
        self.assertEqual(row["tool_calls"], 2)

    def test_unsupported_host_is_not_recorded(self):
        self._append(_zcode_line())
        self.assertIsNone(update_from_transcript(self.path, "cursor", "s3"))
        self.assertIsNone(MetricsTracker().get_usage_session("s3"))

    def test_cache_write_is_stored_and_priced(self):
        """Cache creation bills at its own rate: dropping the bucket would
        understate the session cost by the whole write premium."""
        self._append(_zcode_line(output=10, input_tokens=10_000, cache=6_000, cache_write=3_000))
        row = update_from_transcript(self.path, "zcode", "s8")
        self.assertEqual(row["cache_write_tokens"], 3_000)
        self.assertEqual(row["miss_tokens"], 1_000)
        self.assertEqual(MetricsTracker().get_usage_session("s8")["cache_write_tokens"], 3_000)
        cost = MetricsTracker().get_cost_summary()
        expected = (1_000 * 0.27 + 6_000 * 0.07 + 3_000 * 0.27 + 10 * 1.10) / 1_000_000
        self.assertAlmostEqual(cost["usd_api_equiv"], expected, places=6)
        self.assertEqual(cost["cache_hit_pct"], 60.0)

    def test_codex_token_count_rows(self):
        line = json.dumps({
            "payload": {
                "type": "token_count",
                "model": "gpt-5",
                "info": {"last_token_usage": {
                    "input_tokens": 10_000,
                    "cached_input_tokens": 8_000,
                    "output_tokens": 400,
                }},
            }
        })
        self._append(line)
        row = update_from_transcript(self.path, "codex", "s9")
        self.assertEqual(row["miss_tokens"], 2_000)
        self.assertEqual(row["cache_read_tokens"], 8_000)
        self.assertEqual(row["output_tokens"], 400)
        turns = MetricsTracker().get_usage_turns("s9")
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["fresh_tokens"], 2_000)

    def test_antigravity_planner_response(self):
        self._append(json.dumps({
            "type": "PLANNER_RESPONSE",
            "input_tokens": 2_000,
            "cache_read_tokens": 48_000,
            "output_tokens": 300,
        }))
        row = update_from_transcript(self.path, "antigravity", "s10")
        self.assertEqual(row["miss_tokens"], 2_000)
        self.assertEqual(row["cache_read_tokens"], 48_000)
        self.assertEqual(row["last_context_tokens"], 50_000)

    def test_per_turn_rows_are_idempotent_and_priced(self):
        self._append(_zcode_line(output=10), _zcode_line(output=20))
        update_from_transcript(self.path, "zcode", "s11")
        # Re-running the same bytes is a no-op; the rows keep their indexes.
        update_from_transcript(self.path, "zcode", "s11")
        turns = MetricsTracker().get_usage_turns("s11")
        self.assertEqual(len(turns), 2)
        self.assertEqual([t["turn_index"] for t in turns], [0, 1])
        cost = MetricsTracker().get_cost_summary()
        self.assertEqual(cost["output"], 30)

    def test_partial_tail_is_counted_once_when_completed(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(_zcode_line(output=100))  # complete JSON, no newline yet
        self.assertIsNone(update_from_transcript(self.path, "zcode", "s4"))
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write("\n")
        row = update_from_transcript(self.path, "zcode", "s4")
        self.assertEqual(row["output_tokens"], 100)
        self.assertIsNone(update_from_transcript(self.path, "zcode", "s4"))
        self.assertEqual(MetricsTracker().get_usage_session("s4")["output_tokens"], 100)

    def test_percentiles_and_calibrated_budgets(self):
        from tokensafe.usage_ledger import _percentile, compute_output_budgets

        rows = [
            {"agent": "zcode", "source": "measured", "llm_turns": 10, "output_tokens": 1000},
            {"agent": "zcode", "source": "measured", "llm_turns": 10, "output_tokens": 2000},
            {"agent": "zcode", "source": "measured", "llm_turns": 10, "output_tokens": 3000},
            {"agent": "zcode", "source": "measured", "llm_turns": 10, "output_tokens": 4000},
            {"agent": "zcode", "source": "measured", "llm_turns": 10, "output_tokens": 5000},
            {"agent": "zcode", "source": "steps_only", "llm_turns": 5, "output_tokens": 0},
        ]
        cal = compute_output_budgets(rows=rows)
        z = cal["agents"]["zcode"]
        self.assertEqual(z["sessions"], 5)
        self.assertEqual(z["p50"], 300.0)
        self.assertEqual(z["p90"], 460.0)
        self.assertEqual(z["budget"], 500)
        self.assertEqual(_percentile([100], 90), 100.0)

    def test_write_output_budgets_roundtrip(self):
        from tokensafe.usage_ledger import write_output_budgets

        cal = {"agents": {"zcode": 2000}, "default": 2000}
        path = write_output_budgets(cal)
        self.assertTrue(os.path.isfile(path))
        with open(path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["agents"]["zcode"], 2000)

    def test_context_peak_compactions_and_miss_events(self):
        """One row must answer what a long session is billed for: the peak
        prompt, the host compactions, and the uncached reads."""
        self._append(_zcode_line(output=10, input_tokens=100_000, cache=95_000))   # miss 5k
        self._append(_zcode_line(output=10, input_tokens=300_000, cache=270_000))  # peak, miss 30k
        self._append(_zcode_line(output=10, input_tokens=80_000, cache=70_000))    # compaction
        row = update_from_transcript(self.path, "zcode", "s6")
        self.assertEqual(row["peak_context_tokens"], 300_000)
        self.assertEqual(row["last_context_tokens"], 80_000)
        self.assertEqual(row["compactions"], 1)
        self.assertEqual(row["miss_tokens"], 45_000)
        self.assertEqual(row["miss_events"], 1)
        stored = MetricsTracker().get_usage_session("s6")
        self.assertEqual(stored["peak_context_tokens"], 300_000)
        self.assertEqual(stored["compactions"], 1)
        self.assertEqual(stored["miss_events"], 1)

    def test_claude_context_sums_the_cached_and_uncached_prompt(self):
        self._append(_claude_line(output=10, input_tokens=2_000, cache=48_000))
        row = update_from_transcript(self.path, "claude_code", "s7")
        self.assertEqual(row["last_context_tokens"], 50_000)
        self.assertEqual(row["miss_tokens"], 2_000)

    def test_summary_reports_per_call_and_per_tool_call(self):
        self._append(_zcode_line(output=100, tools=1), _zcode_line(output=200, tools=1))
        update_from_transcript(self.path, "zcode", "s5")
        summary = MetricsTracker().get_usage_summary()
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["measured_sessions"], 1)
        self.assertEqual(summary["output_tokens"], 300)
        self.assertEqual(summary["output_per_call"], 150.0)
        self.assertEqual(summary["output_per_tool_call"], 150.0)
        self.assertEqual(summary["reasoning_share_pct"], 0.0)



def _zcode_session_line(steps=1, input_tokens=38_144, output=269, cache_read=2_000,
                        tools=2, model="deepseek-flash", created_ms=1797445349923):
    parts = [{"data": {"type": "step-start"}}]
    parts += [{"data": {"type": "tool"}} for _ in range(tools)]
    parts += [{"data": {"type": "reasoning", "text": "why" * 10}}]
    parts += [
        {"data": {"type": "step-finish", "reason": "tool-calls", "cost": 0,
                  "tokens": {"total": input_tokens + output, "input": input_tokens,
                             "output": output, "reasoning": 0,
                             "cache": {"read": cache_read, "write": 0}}}}
        for _ in range(steps)
    ]
    return json.dumps({
        "record_type": "message",
        "id": "msg_1",
        "sequence": 1,
        "time_created": created_ms,
        "session_id": "sess_1",
        "data": {"role": "assistant", "modelId": model, "model": model,
                 "time": {"created": created_ms, "completed": created_ms}},
        "parts": parts,
    })


class ZCodeSessionTranscriptTest(unittest.TestCase):
    """The Stop hook transcript is the db-backed session record, not model-io."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "sess_1.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _append(self, *lines):
        with open(self.path, "a", encoding="utf-8") as f:
            for line in lines:
                f.write(line + "\n")

    def test_step_finish_parts_fill_the_ledger(self):
        self._append(_zcode_session_line(), _zcode_session_line(tools=1))
        row = update_from_transcript(self.path, "zcode", "zcode-sess-1")
        self.assertEqual(row["llm_turns"], 2)
        self.assertEqual(row["input_tokens"], 2 * 38_144)
        self.assertEqual(row["output_tokens"], 2 * 269)
        self.assertEqual(row["cache_read_tokens"], 2 * 2_000)
        self.assertEqual(row["tool_calls"], 3)
        self.assertEqual(row["model"], "deepseek-flash")
        self.assertGreater(row["offset"], 0)

    def test_turn_usage_rows_are_not_double_counted(self):
        turn_usage = json.dumps({"record_type": "turn_usage", "input_tokens": 38_144,
                                 "output_tokens": 269, "cache_read_input_tokens": 2_000,
                                 "session_id": "sess_1"})
        self._append(_zcode_session_line(), turn_usage)
        row = update_from_transcript(self.path, "zcode", "zcode-sess-2")
        self.assertEqual(row["llm_turns"], 1)
        self.assertEqual(row["input_tokens"], 38_144)

    def test_turn_inputs_carry_ts_and_the_full_prompt(self):
        self._append(_zcode_session_line())
        update_from_transcript(self.path, "zcode", "zcode-sess-3")
        first = MetricsTracker().get_last_turn_inputs("zcode-sess-3")
        self.assertTrue(first, "turn_inputs row must be written")
        self.assertTrue(first["ts"], "ts must come from the record timestamp")
        self.assertEqual(first["total_tokens"], 38_144)


class AntigravityTurnUsageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_created_at_tool_calls_and_thinking_are_read(self):
        line = json.dumps({
            "step_index": 4, "source": "MODEL", "type": "PLANNER_RESPONSE",
            "status": "DONE", "created_at": "2026-12-16T21:30:16Z",
            "model": "gemini-4-neon-high", "input_tokens": 19_108,
            "cache_read_tokens": 100_000, "output_tokens": 899,
            "thinking": "x" * 50,
            "tool_calls": [{"name": "run_command"}, {"name": "read_file"}],
        })
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(line + "\n")
        row = update_from_transcript(self.path, "antigravity", "agy-1")
        self.assertEqual(row["tool_calls"], 2)
        self.assertEqual(row["reasoning_chars"], 50)
        turns = MetricsTracker().get_usage_turns("agy-1")
        self.assertEqual(turns[0]["ts"], "2026-12-16T21:30:16Z")
        last = MetricsTracker().get_last_turn_inputs("agy-1")
        # Prompt = uncached input + cache read, not the uncached part alone.
        self.assertEqual(last["total_tokens"], 119_108)


if __name__ == "__main__":
    unittest.main()
