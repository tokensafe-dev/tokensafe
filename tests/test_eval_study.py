"""Tests for tokensafe.eval_study and eval_harness study/firewall integration."""

import json
import os
import tempfile
import unittest

from tokensafe import eval_harness
from tokensafe.eval_study import (
    StudyConfigError,
    StudyStore,
    bootstrap_ratio_ci,
    compute_weighted_tokens,
    parse_weights,
)


class _CountingClient:
    model = "deepseek-chat"
    temperature = 0.0
    reasoning_effort = ""

    def __init__(self, answer: str, prompt_tokens: int = 1000, cached: int = 0):
        self.answer = answer
        self.prompt_tokens = prompt_tokens
        self.cached = cached
        self.chat_calls = 0

    def chat(self, messages, tools):
        self.chat_calls += 1
        if not any(m.get("role") == "tool" for m in messages):
            return (
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "write_answer",
                                "arguments": json.dumps({"content": self.answer}),
                            },
                        }
                    ],
                },
                {
                    "prompt_tokens": self.prompt_tokens,
                    "prompt_cache_hit_tokens": self.cached,
                    "completion_tokens": 20,
                },
            )
        return (
            {"role": "assistant", "content": "ok"},
            {"prompt_tokens": self.prompt_tokens + 100, "prompt_cache_hit_tokens": self.cached, "completion_tokens": 5},
        )


class TestEvalStudy(unittest.TestCase):
    def test_weights_and_weighted_tokens(self) -> None:
        w = parse_weights(["uncached_input=2", "cached_input=0.5", "output=4"])
        wt = compute_weighted_tokens(
            {"input_tokens": 1000, "cache_hit_tokens": 400, "output_tokens": 50},
            w,
        )
        # uncached=600*2 + cached=400*0.5 + output=50*4 = 1200 + 200 + 200 = 1600
        self.assertEqual(wt, 1600.0)

    def test_bootstrap_ratio_ci_distinguishable_and_deterministic(self) -> None:
        base = [100, 105, 98, 102, 110, 99]
        cand = [50, 52, 49, 51, 55, 48]
        r1 = bootstrap_ratio_ci(base, cand, seed=42)
        r2 = bootstrap_ratio_ci(base, cand, seed=42)
        self.assertEqual(r1, r2)
        self.assertIsNotNone(r1)
        self.assertEqual(r1["method"], "bootstrap_percentile")
        self.assertLess(r1["ci_95_high"], 1.0)
        self.assertTrue(r1["distinguishable_from_one"])

        small = bootstrap_ratio_ci([100, 110, 95], [50, 55, 48])
        self.assertEqual(small["method"], "lognormal_t")
        self.assertTrue(small["distinguishable_from_one"])

    def test_study_store_rejects_inside_repo_and_frozen_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            study = os.path.join(tmp, "study")
            os.makedirs(repo)

            with self.assertRaises(StudyConfigError):
                StudyStore(os.path.join(repo, "study"), repo_paths=[repo])

            tasks = [{"id": "t1", "prompt": "hi", "oracle": [{"name": "ok", "regex": "ok"}]}]
            store = StudyStore(study, repo_paths=[repo])
            store.ensure_compatible(tasks=tasks, arms=["plain", "default"], model="m1", max_steps=6)
            store.append_row({"repo": "repo", "run": 1, "task": "t1", "arm": "plain", "solved": True, "tokens": {}, "cost_usd": 0.01, "wall_s": 1.0, "steps": 1, "tool_calls": 1, "replay_share": 0.0, "schema_share_of_input": 0.0, "verify_share_of_wall": 0.0, "bytes_returned": 10})

            with self.assertRaises(StudyConfigError):
                store.ensure_compatible(tasks=tasks, arms=["plain", "default"], model="m2", max_steps=6)

    def test_incremental_runs_and_markdown_ci_rendering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            study = os.path.join(tmp, "study")
            os.makedirs(repo)
            with open(os.path.join(repo, "mod.py"), "w", encoding="utf-8") as fh:
                fh.write("def fn():\n    return 42\n")

            tasks = [{"id": "t1", "prompt": "find fn", "oracle": [{"name": "fn", "regex": "fn"}]}]
            client = _CountingClient("fn")
            r1 = eval_harness.run_matrix(
                tasks, ["plain", "default"], repo, client, runs=2, max_steps=3, study_dir=study
            )
            self.assertEqual(len(r1["rows"]), 4)
            calls_after_2 = client.chat_calls

            # Increasing to runs=3 should only run the 2 missing runs (plain + default for run 3).
            r2 = eval_harness.run_matrix(
                tasks, ["plain", "default"], repo, client, runs=3, max_steps=3, study_dir=study
            )
            self.assertEqual(len(r2["rows"]), 6)
            self.assertEqual(client.chat_calls, calls_after_2 + 4)
            self.assertIn("default", r2["comparisons"])
            md = eval_harness.render_markdown(r2)
            self.assertIn("Task-Effort Ratios (95% CI)", md)

    def test_eval_firewall_blocks_private_path_during_plain_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            secret = os.path.join(tmp, "secret_oracle.json")
            os.makedirs(repo)
            with open(secret, "w", encoding="utf-8") as fh:
                fh.write('{"oracle": "top-secret"}')
            tools = eval_harness._plain_tools(
                repo, repo, firewall=eval_harness.__dict__.get("FirewallPolicy")
            )
            from tokensafe.oracle_firewall import FirewallPolicy

            fw_tools = eval_harness._plain_tools(repo, repo, firewall=FirewallPolicy(repo, denied_paths=[secret]))
            res = fw_tools["read_file"](path=secret)
            self.assertIn("firewall blocked", res)


if __name__ == "__main__":
    unittest.main()
