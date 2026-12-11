"""Eval harness: task specs, oracle scoring and the derived decision metrics."""

import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import eval_harness


class FakeClient:
    """Two calls: write the answer, then stop. No network."""

    model = "deepseek-chat"
    temperature = 0.0
    reasoning_effort = ""

    def __init__(self, answer):
        self.answer = answer
        self.calls = 0

    def chat(self, messages, tools):
        self.calls += 1
        if not any(message.get("role") == "tool" for message in messages):
            return (
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "write_answer",
                                "arguments": json.dumps({"content": self.answer}),
                            },
                        }
                    ],
                },
                {"prompt_tokens": 1_200, "completion_tokens": 40},
            )
        return (
            {"role": "assistant", "content": "done"},
            {"prompt_tokens": 1_500, "completion_tokens": 5},
        )


TASK = {
    "id": "finds-the-helper",
    "prompt": "Which function returns one? Write its name and file.",
    "oracle": [
        {"name": "function", "regex": "one_helper"},
        {"name": "file", "regex": "lib\\.py"},
    ],
}


class TestEvalHarness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        with open(os.path.join(self.repo, "lib.py"), "w", encoding="utf-8") as handle:
            handle.write("def one_helper():\n    return 1\n")
        self._saved = os.environ.get("TOKENSAFE_DATA_DIR")
        self.data_dir = tempfile.mkdtemp(prefix="ts_eval_data_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data_dir, ignore_errors=True))
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._saved

    def test_load_tasks_rejects_a_missing_oracle(self):
        path = os.path.join(self._tmp.name, "bad.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"tasks": [{"id": "x", "prompt": "y"}]}, handle)
        with self.assertRaises(ValueError):
            eval_harness.load_tasks(path)

    def test_oracle_scores_the_answer(self):
        passed, failed = eval_harness.evaluate_answer(
            "one_helper in lib.py\n", TASK["oracle"]
        )
        self.assertEqual((passed, failed), (2, []))
        passed, failed = eval_harness.evaluate_answer("nothing useful\n", TASK["oracle"])
        self.assertEqual(passed, 0)
        self.assertEqual(len(failed), 2)

    def test_report_carries_turns_replay_schema_and_gates(self):
        report = eval_harness.run_matrix(
            [TASK], ["plain", "tokensafe"], self.repo, FakeClient("one_helper in lib.py"),
            runs=1, max_steps=3, budget_usd=1.0,
        )
        for arm in ("plain", "tokensafe"):
            summary = report["arms"][arm]
            self.assertEqual(summary["solved"], 1, arm)
            self.assertEqual(summary["mean_steps"], 2)
            self.assertGreater(summary["mean_schema_share_of_input"], 0)
        row = report["rows"][0]
        self.assertGreater(row["replay_share"], 0)
        self.assertGreater(row["bytes_per_call"], 0)
        self.assertGreater(row["schema_tokens"], 0)
        self.assertEqual(row["oracle_passed"], 2)
        self.assertEqual(row["failed_checks"], [])


class RunTestsClient:
    # Calls run_tests once, then stops.
    model = "deepseek-chat"
    temperature = 0.0
    reasoning_effort = ""

    def chat(self, messages, tools):
        if not any(message.get("role") == "tool" for message in messages):
            return (
                {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function",
                                                   "function": {"name": "run_tests", "arguments": "{}"}}]},
                {"prompt_tokens": 800, "completion_tokens": 10},
            )
        return ({"role": "assistant", "content": "done"},
                {"prompt_tokens": 900, "completion_tokens": 5})


class TestEditTasks(unittest.TestCase):
    def _task(self, passing):
        good = ("import unittest\nfrom pkg.mod import value\n\n\nclass T(unittest.TestCase):\n"
                "    def test_v(self):\n        self.assertEqual(value(), 2)\n")
        bad = good.replace("value(), 2", "value(), 3")
        return {
            "id": "edit-case",
            "kind": "edit",
            "prompt": "run the tests",
            "verify_cmd": "{python} -m unittest discover -s tests -q",
            "fixture": {"pkg/__init__.py": "", "pkg/mod.py": "def value():\n    return 2\n",
                        "tests/test_mod.py": good if passing else bad},
            "oracle": [],
        }

    def test_passing_tests_score_the_edit_task(self):
        row = eval_harness.run_task(RunTestsClient(), self._task(True), "plain", tempfile.mkdtemp(), 3, 1.0)
        self.assertTrue(row["solved"])
        self.assertGreater(row["verify_share_of_wall"], 0)

    def test_failing_tests_do_not_score(self):
        row = eval_harness.run_task(RunTestsClient(), self._task(False), "tokensafe", tempfile.mkdtemp(), 3, 1.0)
        self.assertFalse(row["solved"])
        self.assertEqual(row["failed_checks"], ["tests still failing"])

class TestArtifactsAndRender(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        with open(os.path.join(self.repo, "lib.py"), "w", encoding="utf-8") as handle:
            handle.write("def one_helper():\n    return 1\n")
        self._saved = os.environ.get("TOKENSAFE_DATA_DIR")
        self.data_dir = tempfile.mkdtemp(prefix="ts_eval_artifacts_")
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._saved

    def test_artifacts_land_outside_the_tree(self):
        report = eval_harness.run_matrix(
            [TASK], ["plain"], self.repo, FakeClient("one_helper in lib.py"), runs=1,
            max_steps=2, budget_usd=1.0,
        )
        paths = eval_harness.write_artifacts(report)
        self.assertTrue(os.path.exists(paths["json"]))
        self.assertNotIn(self.repo, os.path.dirname(paths["json"]))

    def test_render_markdown_lists_each_arm(self):
        report = eval_harness.run_matrix(
            [TASK], ["plain", "tokensafe+exp"], self.repo, FakeClient("one_helper in lib.py"),
            runs=1, max_steps=2, budget_usd=1.0,
        )
        text = eval_harness.render_markdown(report)
        self.assertIn("tokensafe+exp", text)
class ChatOnlyClient:
    """Answers in the final message and never calls write_answer."""

    model = "deepseek-chat"
    temperature = 0.0
    reasoning_effort = ""

    def chat(self, messages, tools):
        return (
            {"role": "assistant", "content": "one_helper lives in lib.py"},
            {"prompt_tokens": 900, "completion_tokens": 20},
        )


class TestChatAnswerFallback(unittest.TestCase):
    def test_an_answer_in_chat_still_scores(self):
        repo = tempfile.mkdtemp(prefix="ts_eval_chat_")
        self.addCleanup(lambda: __import__("shutil").rmtree(repo, ignore_errors=True))
        with open(os.path.join(repo, "lib.py"), "w", encoding="utf-8") as handle:
            handle.write("def one_helper():\n    return 1\n")
        row = eval_harness.run_task(ChatOnlyClient(), dict(TASK), "plain", repo, 2, 1.0)
        self.assertTrue(row["solved"], row)
        self.assertEqual(row["steps"], 1)
        self.assertEqual(row["failed_checks"], [])


if __name__ == "__main__":
    unittest.main()
