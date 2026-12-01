"""Cold-cache and idle-gap warnings in the Live Burn Guard."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.burn_monitor import evaluate_burn_warnings


def _warnings(**overrides):
    snapshot = {
        "model": "some-model",
        "turns_sampled": 4,
        "last_input_tokens": 40_000,
        "last_cache_read_tokens": 30_000,
        "cache_hit_pct": 75.0,
        "tools_schema_tokens": 0,
        "tool_schema_tokens": 0,
        "active_parallel_sessions": 0,
        "reasoning_chars": 0,
        "visible_chars": 1000,
        "rate_limit_hits": {},
        "max_gap_seconds": 10.0,
    }
    snapshot.update(overrides)
    return {w["code"]: w["message"] for w in evaluate_burn_warnings(snapshot)}


class TestCacheWarnings(unittest.TestCase):
    def test_idle_gap_at_large_context_fires_cache_ttl_idle(self):
        codes = _warnings(last_input_tokens=153_473, max_gap_seconds=285.0, cache_hit_pct=0.0,
                          last_cache_read_tokens=0)
        self.assertIn("cache_ttl_idle", codes)
        self.assertIn("285s", codes["cache_ttl_idle"])

    def test_idle_gap_at_small_context_stays_quiet(self):
        codes = _warnings(last_input_tokens=40_000, max_gap_seconds=285.0)
        self.assertNotIn("cache_ttl_idle", codes)

    def test_short_gap_at_large_context_stays_quiet(self):
        codes = _warnings(last_input_tokens=153_473, max_gap_seconds=30.0)
        self.assertNotIn("cache_ttl_idle", codes)

    def test_zero_cache_hit_on_large_prompt_fires_cold_restart(self):
        codes = _warnings(last_input_tokens=183_781, cache_hit_pct=0.0, last_cache_read_tokens=0)
        self.assertIn("cold_restart", codes)
        self.assertIn("0% cache hit", codes["cold_restart"])

    def test_healthy_snapshot_has_no_cache_warnings(self):
        codes = _warnings()
        self.assertNotIn("cache_ttl_idle", codes)
        self.assertNotIn("cold_restart", codes)

    def test_300k_context_asks_for_a_handoff_instead_of_bloat(self):
        """Past 300k the next host compaction re-bills the whole prompt once;
        the warning has to say that, not just 'consider compacting'."""
        codes = _warnings(last_input_tokens=320_000)
        self.assertIn("context_handoff", codes)
        self.assertNotIn("context_bloat", codes)
        self.assertIn("re-bills it once", codes["context_handoff"])

    def test_handoff_threshold_is_configurable(self):
        with patch.dict(os.environ, {"TOKENSAFE_CONTEXT_HANDOFF": "1000"}):
            codes = _warnings(last_input_tokens=5000)
        self.assertIn("context_handoff", codes)

    def test_existing_warnings_still_fire(self):
        codes = _warnings(last_input_tokens=150_000, tool_schema_tokens=20_000,
                          active_parallel_sessions=2)
        self.assertIn("context_bloat", codes)
        self.assertIn("tool_schema_bloat", codes)
        self.assertIn("parallel_sessions", codes)

    def test_heavy_output_turn_fires_output_heavy(self):
        codes = _warnings(last_output_tokens=2500)
        self.assertIn("output_heavy", codes)
        self.assertIn("2,500", codes["output_heavy"])

    def test_light_output_turn_stays_quiet(self):
        codes = _warnings(last_output_tokens=800)
        self.assertNotIn("output_heavy", codes)

    def test_output_budget_env_override(self):
        os.environ["TOKENSAFE_OUTPUT_BUDGET"] = "5000"
        try:
            codes = _warnings(last_output_tokens=2500)
        finally:
            os.environ.pop("TOKENSAFE_OUTPUT_BUDGET", None)
        self.assertNotIn("output_heavy", codes)

    def test_calibration_file_sets_per_agent_budget(self):
        data_dir = tempfile.mkdtemp(prefix="tokensafe_budget_")
        self.addCleanup(shutil.rmtree, data_dir, ignore_errors=True)
        with open(os.path.join(data_dir, "output_budget.json"), "w", encoding="utf-8") as f:
            json.dump({"agents": {"zcode": {"sessions": 3, "p50": 500.0, "p90": 850.0, "budget": 900}}, "default": 2000}, f)
        with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": data_dir}, clear=False):
            os.environ.pop("TOKENSAFE_OUTPUT_BUDGET", None)
            codes = _warnings(agent="zcode", last_output_tokens=1000)
        self.assertIn("output_heavy", codes)
        with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": data_dir, "TOKENSAFE_OUTPUT_BUDGET": "5000"}, clear=False):
            codes = _warnings(agent="zcode", last_output_tokens=1000)
        self.assertNotIn("output_heavy", codes)


class TestStreamUsageRequest(unittest.TestCase):
    def test_openai_stream_gets_include_usage(self):
        from tokensafe.proxy import _ensure_stream_usage
        payload = {"stream": True, "messages": []}
        self.assertTrue(_ensure_stream_usage(payload, "deepseek"))
        self.assertEqual(payload["stream_options"], {"include_usage": True})

    def test_idempotent(self):
        from tokensafe.proxy import _ensure_stream_usage
        payload = {"stream": True, "stream_options": {"include_usage": True}}
        self.assertFalse(_ensure_stream_usage(payload, "openai"))
        self.assertEqual(payload["stream_options"], {"include_usage": True})

    def test_non_stream_and_anthropic_untouched(self):
        from tokensafe.proxy import _ensure_stream_usage
        non_stream = {"messages": []}
        self.assertFalse(_ensure_stream_usage(non_stream, "openai"))
        self.assertNotIn("stream_options", non_stream)
        anthropic = {"stream": True}
        self.assertFalse(_ensure_stream_usage(anthropic, "anthropic"))
        self.assertNotIn("stream_options", anthropic)

    def test_env_opt_out(self):
        from tokensafe.proxy import _ensure_stream_usage
        payload = {"stream": True}
        os.environ["TOKENSAFE_STREAM_USAGE"] = "0"
        try:
            self.assertFalse(_ensure_stream_usage(payload, "openai"))
        finally:
            os.environ.pop("TOKENSAFE_STREAM_USAGE", None)
        self.assertNotIn("stream_options", payload)


class TestZcodeGapExtraction(unittest.TestCase):
    """The ZCode scanner must surface the idle gap its siblings already compute."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe-burn-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, ".zcode", "cli", "rollout"))
        self.old_home = os.environ.get("HOME")

    def tearDown(self):
        if self.old_home is not None:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rollout(self, rows):
        path = os.path.join(self.home, ".zcode", "cli", "rollout", "model-io-sess_test.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")
        return path

    def test_gap_is_measured_from_started_at(self):
        from tokensafe import burn_monitor
        rows = [
            {"startedAt": "2026-11-29T12:18:31Z",
             "response": {"usage": {"input_tokens": 120_000, "cache_read_input_tokens": 100_000}}},
            {"startedAt": "2026-11-29T12:23:16Z",
             "response": {"usage": {"input_tokens": 153_473, "cache_read_input_tokens": 0}}},
        ]
        self._rollout(rows)
        snapshot = burn_monitor._scan_zcode_tail(home=self.home)
        self.assertIsNotNone(snapshot)
        self.assertGreaterEqual(snapshot.get("max_gap_seconds", 0), 280.0)
        self.assertLess(snapshot.get("max_gap_seconds", 0), 290.0)


if __name__ == "__main__":
    unittest.main()
