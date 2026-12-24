"""Tests for sequential 4-arm memory evaluation protocol in eval_harness."""

import os
import shutil
import tempfile
import unittest
from unittest import mock

from tokensafe.eval_harness import parse_arm, render_markdown, run_matrix
from tokensafe.project_memory import ProjectMemory


class _FakeClient:
    model = "fake-eval-model"

    def __init__(self):
        self.seen_system_prompts = []

    def chat(self, messages, tools=None, **kwargs):
        sys_msg = messages[0]["content"] if messages else ""
        self.seen_system_prompts.append(sys_msg)
        if not any(m.get("role") == "tool" for m in messages):
            return (
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "write_answer", "arguments": '{"content": "ok port 7443"}'},
                        }
                    ],
                },
                {"prompt_tokens": 100, "completion_tokens": 20},
            )
        return (
            {"role": "assistant", "content": "done"},
            {"prompt_tokens": 100, "completion_tokens": 10},
        )


class EvalSequentialArmsTest(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="ts_eval_seq_repo_")
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        with open(os.path.join(self.repo, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("PORT = 7443\n")

    def test_parse_arm_memory_modifiers(self):
        for mod in ("nomem", "mem", "mem_naive", "full_ctx"):
            base, mods = parse_arm(f"default+{mod}")
            self.assertEqual(base, "default")
            self.assertEqual(mods["mem"], mod)
        with self.assertRaises(ValueError):
            parse_arm("default+nomem+mem")

    def test_sequential_matrix_shares_data_per_arm_and_isolates_across_arms(self):
        tasks = [
            {
                "id": "t1",
                "prompt": "Check staging port 7443 configuration",
                "seed_rules": [{"text": "Always use staging port 7443 for API checks", "topic": "staging-port"}],
                "oracle": [{"name": "port", "regex": "7443"}],
            },
            {
                "id": "t2",
                "prompt": "Verify staging port 7443 API response",
                "oracle": [{"name": "port", "regex": "7443"}],
            },
            {
                "id": "t3",
                "prompt": "Unrelated quantum physics check 7443",
                "oracle": [{"name": "port", "regex": "7443"}],
            },
        ]
        seen_dirs_by_arm = {}
        orig_remember = ProjectMemory.remember

        def _spy_remember(self, *args, **kwargs):
            seen_dirs_by_arm.setdefault(os.environ.get("TOKENSAFE_EVAL_MEMORY_MODE", ""), set()).add(
                os.environ.get("TOKENSAFE_DATA_DIR", "")
            )
            return orig_remember(self, *args, **kwargs)

        client = _FakeClient()
        with mock.patch.object(ProjectMemory, "remember", _spy_remember):
            report = run_matrix(
                tasks,
                ["default+nomem", "default+mem_naive", "default+mem", "default+full_ctx"],
                self.repo,
                client,
                runs=1,
                max_steps=3,
                budget_usd=1.0,
                sequential=True,
            )

        # Each memory-enabled arm used ONE shared data dir across its 3 tasks, distinct from the other arm.
        self.assertEqual(len(seen_dirs_by_arm.get("mem", set())), 1)
        self.assertEqual(len(seen_dirs_by_arm.get("mem_naive", set())), 1)
        self.assertNotEqual(seen_dirs_by_arm["mem"], seen_dirs_by_arm["mem_naive"])

        arms = report["arms"]
        self.assertEqual(arms["default+nomem"]["early_half_solved"], "2/2")
        self.assertEqual(arms["default+nomem"]["late_half_solved"], "1/1")
        self.assertEqual(arms["default+mem"]["u_rules_preserved_rate"], 1.0)
        self.assertIsNotNone(arms["default+mem"]["delta_cost_vs_nomem_pct"])

        md = render_markdown(report)
        self.assertIn("## Sequential Memory Summary", md)
        self.assertIn("default+mem", md)


if __name__ == "__main__":
    unittest.main()
