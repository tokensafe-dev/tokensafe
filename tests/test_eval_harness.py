"""Eval harness: task specs, oracle scoring and the derived decision metrics."""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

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
            [TASK], ["plain", "default"], self.repo, FakeClient("one_helper in lib.py"),
            runs=1, max_steps=3, budget_usd=1.0,
        )
        self.assertEqual(list(report["arms"]), ["plain", "default"])
        for arm in ("plain", "default"):
            summary = report["arms"][arm]
            self.assertEqual(summary["solved"], 1, arm)
            self.assertEqual(summary["mean_steps"], 2)
            self.assertGreater(summary["mean_schema_share_of_input"], 0)
        # The default arm declares the product's own schemas, the plain one three stubs.
        self.assertGreater(
            report["arms"]["default"]["mean_schema_share_of_input"],
            report["arms"]["plain"]["mean_schema_share_of_input"],
        )
        row = report["rows"][0]
        self.assertGreater(row["replay_share"], 0)
        self.assertGreater(row["bytes_per_call"], 0)
        gate_names = {gate["metric"] for gate in report["gates"]}
        self.assertIn("verify_share_of_wall", gate_names)
        self.assertIn("schema_share_of_input", gate_names)
        # Bytes per call is a column, not a gate: the absolute budget equalled
        # TokenSafe's own wire cap, and a comparison with plain says nothing on
        # edit-only tasks. replay_share is a diagnostic column too.
        self.assertNotIn("median_bytes_per_call", gate_names)
        self.assertNotIn("bytes_per_call[default]", gate_names)
        self.assertNotIn("replay_share", gate_names)
        self.assertTrue(any(name.startswith("cost_per_solved[") for name in gate_names))
        self.assertGreater(row["schema_tokens"], 0)
        self.assertEqual(row["oracle_passed"], 2)
        self.assertEqual(row["failed_checks"], [])

    def test_a_gate_is_a_budget_and_over_names_the_work(self):
        rows = []
        for arm, verify, schema, per_call in (
            ("plain", 0.01, 0.02, 900.0),
            ("default", 0.31, 0.08, 1200.0),
            ("lean", 0.02, 0.21, 9000.0),
        ):
            rows.append({
                "arm": arm, "task": "t", "repo": "r", "solved": True, "steps": 2,
                "tool_calls": 2, "replay_share": 0.5, "cost_usd": 0.002,
                "wall_s": 1.0, "tool_ms": 10.0, "bytes_returned": 1800.0,
                "verify_share_of_wall": verify, "schema_share_of_input": schema,
                "bytes_per_call": per_call,
            })
        gates = {gate["metric"]: gate for gate in eval_harness.summarize(rows)["gates"]}
        # Each budget is read off the worst shipped TokenSafe arm, not off plain.
        self.assertFalse(gates["verify_share_of_wall"]["ok"])
        self.assertEqual(gates["verify_share_of_wall"]["value"], 0.31)
        self.assertIn("testd", gates["verify_share_of_wall"]["action"])
        self.assertFalse(gates["schema_share_of_input"]["ok"])
        self.assertEqual(gates["schema_share_of_input"]["value"], 0.21)
        # Bytes stay a column: on edit-only tasks an apply_edits answer (it
        # carries the verdict) is bigger than a plain write, which says nothing
        # about reading.
        self.assertNotIn("median_bytes_per_call", gates)
        self.assertNotIn("bytes_per_call[default]", gates)
        text = eval_harness.render_markdown(eval_harness.summarize(rows))
        self.assertIn("OVER: `verify_share_of_wall` = 0.31 (threshold 0.2) — testd", text)
        self.assertIn("| median bytes per tool call | 900.0 | 1200.0 | 9000.0 |", text)
        self.assertNotIn("clears:", text)
        # Under every budget, and under plain on cost, reads as ok.
        for row in rows:
            row["verify_share_of_wall"] = 0.02
            row["schema_share_of_input"] = 0.08
        gates = {gate["metric"]: gate for gate in eval_harness.summarize(rows)["gates"]}
        self.assertTrue(all(gate["ok"] for gate in gates.values()), gates)
        self.assertIn("ok: `cost_per_solved[default]` = 0.002 (threshold 0.002)",
                      eval_harness.render_markdown(eval_harness.summarize(rows)))

    def test_the_cost_gate_compares_each_tokensafe_arm_with_plain(self):
        rows = []
        for arm, cost in (("plain", 0.004), ("default", 0.002), ("lean", 0.005)):
            rows.append({
                "arm": arm, "task": "t", "repo": "r", "solved": True, "steps": 2,
                "tool_calls": 2, "replay_share": 0.5, "cost_usd": cost, "wall_s": 1.0,
                "tool_ms": 10.0, "bytes_returned": 1800.0, "verify_share_of_wall": 0.0,
                "schema_share_of_input": 0.05, "bytes_per_call": 900.0,
            })
        gates = {gate["metric"]: gate for gate in eval_harness.summarize(rows)["gates"]}
        self.assertTrue(gates["cost_per_solved[default]"]["ok"])
        self.assertFalse(gates["cost_per_solved[lean]"]["ok"])
        self.assertNotIn("cost_per_solved[plain]", gates)
        self.assertEqual(gates["cost_per_solved[lean]"]["threshold"], 0.004)

    def test_smoke_rows_run_but_stay_out_of_the_summary(self):
        base = {
            "arm": "default", "task": "edit", "repo": "r", "solved": True, "steps": 3,
            "tool_calls": 2, "replay_share": 0.5, "cost_usd": 0.002, "wall_s": 1.0,
            "tool_ms": 10.0, "bytes_returned": 1800.0, "verify_share_of_wall": 0.05,
            "schema_share_of_input": 0.05, "bytes_per_call": 900.0,
        }
        smoke = dict(base, task="read", smoke=True, solved=False, steps=12, cost_usd=0.02)
        summary = eval_harness.summarize([base, smoke])["arms"]["default"]
        self.assertEqual((summary["runs"], summary["solved"]), (1, 1))
        self.assertEqual(summary["mean_steps"], 3)
        self.assertEqual(summary["cost_per_solved"], 0.002)
        report = dict(eval_harness.summarize([base, smoke]), rows=[base, smoke])
        text = eval_harness.render_markdown(report)
        self.assertIn("tasks: 2 (1 smoke", text)

    def test_several_repos_are_summarised_per_repo_and_arm(self):
        rows = []
        for repo, plain_cost, default_cost in (("alpha", 0.004, 0.002), ("beta", 0.001, 0.003)):
            for arm, cost in (("plain", plain_cost), ("default", default_cost)):
                rows.append({
                    "arm": arm, "task": "t", "repo": repo, "solved": True, "steps": 2,
                    "tool_calls": 2, "replay_share": 0.5, "cost_usd": cost, "wall_s": 1.0,
                    "tool_ms": 10.0, "bytes_returned": 1800.0, "verify_share_of_wall": 0.0,
                    "schema_share_of_input": 0.05, "bytes_per_call": 900.0,
                })
        report = eval_harness.summarize(rows)
        self.assertEqual(list(report["arms"]), ["alpha:plain", "alpha:default", "beta:plain", "beta:default"])
        self.assertEqual(report["repos"], ["alpha", "beta"])
        gates = {gate["metric"]: gate for gate in report["gates"]}
        self.assertTrue(gates["cost_per_solved[alpha:default]"]["ok"])
        self.assertFalse(gates["cost_per_solved[beta:default]"]["ok"])
        self.assertEqual(gates["cost_per_solved[beta:default]"]["threshold"], 0.001)

    def test_the_report_names_a_repo_by_its_folder(self):
        other = tempfile.mkdtemp(prefix="ts_eval_other_")
        self.addCleanup(lambda: __import__("shutil").rmtree(other, ignore_errors=True))
        with open(os.path.join(other, "lib.py"), "w", encoding="utf-8") as handle:
            handle.write("def one_helper():\n    return 1\n")
        report = eval_harness.run_matrix(
            [TASK], ["plain"], self.repo, FakeClient("one_helper in lib.py"), runs=1,
            max_steps=2, budget_usd=1.0, repos=[self.repo, other, self.repo],
        )
        names = [os.path.basename(path) for path in (self.repo, other)]
        self.assertEqual(report["repo"], names)
        self.assertEqual(sorted({row["repo"] for row in report["rows"]}), sorted(names))
        dumped = json.dumps(report)
        self.assertNotIn(self.repo, dumped)
        self.assertNotIn(other, dumped)
        # A repeated --repo is one target, and one budget is split across the rest.
        self.assertEqual(len(report["rows"]), 2)
        paths = eval_harness.write_artifacts(report)
        self.assertTrue(os.path.basename(paths["json"]).endswith("-multi.json"))

    def test_an_unknown_arm_is_refused_before_any_spend(self):
        with self.assertRaises(ValueError) as caught:
            eval_harness.run_task(FakeClient("x"), dict(TASK), "defualt", self.repo, 2, 1.0)
        self.assertIn("defualt", str(caught.exception))
        self.assertIn("default+skel", str(caught.exception))

    def test_the_scratch_workspace_does_not_outlive_the_run(self):
        created = []
        real_mkdtemp = tempfile.mkdtemp

        def spy_mktemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            created.append(path)
            return path

        with patch.object(eval_harness.tempfile, "mkdtemp", spy_mktemp):
            eval_harness.run_task(FakeClient("one_helper in lib.py"), dict(TASK), "plain", self.repo, 3, 1.0)
        # The task workspace and the scratch data dir: none of them outlives the run.
        self.assertGreaterEqual(len(created), 1)
        for path in created:
            self.assertFalse(os.path.exists(path), path)

    def test_arms_declare_the_product_schemas_in_the_provider_shape(self):
        # Sent in the MCP shape, the provider refuses the whole request
        # (`tools[0]: missing field type`) and the arm measures nothing.
        sizes = {}
        for arm in ("default", "lean"):
            client = ToolSpyClient("one_helper in lib.py")
            row = eval_harness.run_task(client, dict(TASK), arm, self.repo, 3, 1.0)
            self.assertTrue(row["solved"], row)
            declared = client.tools
            self.assertEqual({tool["type"] for tool in declared}, {"function"})
            names = [tool["function"]["name"] for tool in declared]
            self.assertIn("apply_edits", names)
            self.assertIn("write_answer", names)
            for tool in declared:
                self.assertEqual(tool["function"]["parameters"]["type"], "object", tool["function"]["name"])
            self.assertNotIn("inputSchema", json.dumps(declared))
            sizes[arm] = row["schema_tokens"]
        self.assertEqual(len(names), 5)  # lean: the four core coding tools + write_answer
        self.assertGreater(sizes["default"], sizes["lean"])

    def test_a_whole_file_read_reaches_the_model_whole_and_as_text(self):
        body = "x = 1\n" * 4000  # 28 KB: far past the driver's default 6,000-char cap

        class ReadThenAnswer(FakeClient):
            seen = []

            def chat(self, messages, tools):
                self.seen = [message["content"] for message in messages if message.get("role") == "tool"]
                if not any(message.get("role") == "tool" for message in messages):
                    call = {"name": "read_file", "arguments": json.dumps({"path": "big.py"})}
                elif len(self.seen) == 1:
                    call = {"name": "write_answer", "arguments": json.dumps({"content": self.answer})}
                else:
                    return ({"role": "assistant", "content": "done"},
                            {"prompt_tokens": 9600, "completion_tokens": 5})
                return (
                    {"role": "assistant",
                     "tool_calls": [{"id": f"c{len(self.seen)}", "type": "function", "function": call}]},
                    {"prompt_tokens": 9000, "completion_tokens": 10},
                )

        with open(os.path.join(self.repo, "big.py"), "w", encoding="utf-8") as handle:
            handle.write(body)
        client = ReadThenAnswer("one_helper in lib.py")
        row = eval_harness.run_task(client, dict(TASK), "plain", self.repo, 4, 1.0)
        # The tool's own text, not a JSON-quoted copy of it, and not cut to look small.
        self.assertEqual(client.seen[0], body)
        self.assertEqual(row["bytes_returned"], float(len(body)) + len('{"ok": true, "bytes": 20}'))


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


class ApplyThenStopClient:
    # One apply_edits through the product, then stops without calling run_tests.
    model = "deepseek-chat"
    temperature = 0.0
    reasoning_effort = ""

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools):
        self.calls += 1
        if self.calls > 1:
            return ({"role": "assistant", "content": "done"},
                    {"prompt_tokens": 900, "completion_tokens": 5})
        edit = {"edits": [{"path": "pkg/mod.py", "hunks": [
            {"target": "return 1", "replacement": ["    return 2"]}]}]}
        return (
            {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {
                "name": "apply_edits", "arguments": json.dumps(edit)}}]},
            {"prompt_tokens": 800, "completion_tokens": 10},
        )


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

    def _broken_task(self):
        # The source is wrong and the test is right: an edit has to fix the source.
        task = self._task(True)
        task["fixture"]["pkg/mod.py"] = "def value():\n    return 1\n"
        task["prompt"] = "tests/test_mod.py fails: fix pkg/mod.py so it passes"
        return task

    def test_passing_tests_score_the_edit_task(self):
        row = eval_harness.run_task(RunTestsClient(), self._task(True), "plain", tempfile.mkdtemp(), 3, 1.0)
        self.assertTrue(row["solved"])
        self.assertGreater(row["verify_share_of_wall"], 0)

    def test_failing_tests_do_not_score(self):
        row = eval_harness.run_task(RunTestsClient(), self._task(False), "default", tempfile.mkdtemp(), 3, 1.0)
        self.assertFalse(row["solved"])
        self.assertEqual(row["failed_checks"], ["tests still failing"])

    def test_the_inline_verify_is_counted_and_the_suite_scores_the_edit(self):
        # The agent applies one edit through the product and never calls run_tests:
        # the verdict came back with the edit, and the score still comes from the
        # suite the harness runs once itself.
        seen = tempfile.mkdtemp(prefix="ts_eval_data_seen_")
        self.addCleanup(lambda: __import__("shutil").rmtree(seen, ignore_errors=True))
        saved = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = seen
        try:
            row = eval_harness.run_task(
                ApplyThenStopClient(), self._broken_task(), "default", tempfile.mkdtemp(), 3, 1.0)
        finally:
            if saved is None:
                os.environ.pop("TOKENSAFE_DATA_DIR", None)
            else:
                os.environ["TOKENSAFE_DATA_DIR"] = saved
        self.assertTrue(row["solved"], row)
        self.assertEqual((row["inline_verify_runs"], row["verify_reused"]), (1, 0), row)
        self.assertGreater(row["verify_share_of_wall"], 0)
        self.assertNotIn("run_tests", row["tool_ms_by_name"])
        # Eval traffic is not a user's savings: nothing landed in the data dir.
        self.assertEqual(os.listdir(seen), [])

    def test_a_fixture_dir_is_read_as_files_next_to_the_tasks_file(self):
        folder = tempfile.mkdtemp(prefix="ts_eval_fx_")
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        os.makedirs(os.path.join(folder, "fx", "pkg"))
        with open(os.path.join(folder, "fx", "pkg", "mod.py"), "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")
        task = {"id": "fx", "prompt": "p", "oracle": [{"name": "a", "regex": "x"}], "fixture_dir": "fx",
                "fixture": {"keep": "me"}}
        path = os.path.join(folder, "tasks.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"tasks": [task]}, handle)
        loaded = eval_harness.load_tasks(path)[0]
        self.assertEqual(loaded["fixture"], {"keep": "me", "pkg/mod.py": "x = 1\n"})
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"tasks": [dict(task, fixture_dir="absent")]}, handle)
        with self.assertRaises(ValueError) as caught:
            eval_harness.load_tasks(path)
        self.assertIn("fixture_dir is not a directory", str(caught.exception))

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

    def test_render_markdown_lists_each_arm_with_what_was_measured(self):
        report = eval_harness.run_matrix(
            [TASK], ["plain", "default+skel"], self.repo, FakeClient("one_helper in lib.py"),
            runs=1, max_steps=2, budget_usd=1.0,
        )
        text = eval_harness.render_markdown(report)
        self.assertIn("default+skel", text)
        # A published report must say what it measured.
        self.assertIn("- model: deepseek-chat", text)
        self.assertIn("- runs per task: 1", text)
        self.assertIn("- repos: " + os.path.basename(self.repo), text)
        self.assertIn("- generated: ", text)
        self.assertNotIn(self.repo, text)
        self.assertNotIn("median bytes returned", text)

    def test_report_notes_name_the_hook_redirect_gap(self):
        protocol = eval_harness.stats_protocol()
        notes = " ".join(protocol.get("notes") or [])
        self.assertIn("redirect", notes.lower())
        self.assertIn("TOKENSAFE_MCP_ENFORCEMENT", notes)
        report = eval_harness.run_matrix(
            [TASK], ["plain"], self.repo, FakeClient("one_helper in lib.py"), runs=1,
            max_steps=2, budget_usd=1.0,
        )
        text = eval_harness.render_markdown(report)
        self.assertIn("## Notes", text)

    def test_publish_writes_into_the_named_folder_only(self):
        report = eval_harness.run_matrix(
            [TASK], ["plain"], self.repo, FakeClient("one_helper in lib.py"), runs=1,
            max_steps=2, budget_usd=1.0,
        )
        target = os.path.join(self._tmp.name, "docs", "eval")
        paths = eval_harness.publish(report, target)
        self.assertEqual(paths["json"], os.path.join(target, "latest.json"))
        with open(paths["json"], encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["arms"]["plain"]["solved"], 1)
        self.assertEqual(sorted(os.listdir(target)), ["latest.json", "latest.md"])
        # From an installed package there is no repo checkout to publish into.
        installed = os.path.join(self._tmp.name, "site-packages", "tokensafe", "eval_harness.py")
        with patch.object(eval_harness, "__file__", installed), self.assertRaises(ValueError) as caught:
            eval_harness.publish(report)
        self.assertIn("--publish-dir", str(caught.exception))
        self.assertFalse(os.path.exists(os.path.join(self._tmp.name, "site-packages", "docs")))


class SearchClient:
    # One scoped_search, then the answer, then stops.
    model = "deepseek-chat"
    temperature = 0.0
    reasoning_effort = ""

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            call = {"name": "scoped_search", "arguments": json.dumps({"query": "one_helper"})}
        elif self.calls == 2:
            call = {"name": "write_answer", "arguments": json.dumps({"content": "one_helper in lib.py"})}
        else:
            return ({"role": "assistant", "content": "done"},
                    {"prompt_tokens": 1200, "completion_tokens": 5})
        return (
            {"role": "assistant",
             "tool_calls": [{"id": f"c{self.calls}", "type": "function", "function": call}]},
            {"prompt_tokens": 1000, "completion_tokens": 10},
        )


class TestSkeletonArm(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        with open(os.path.join(self.repo, "lib.py"), "w", encoding="utf-8") as handle:
            handle.write("def one_helper():\n    return 1\n")
        self._saved = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self._tmp.name, "data")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._saved

    def _search_args(self, arm):
        seen = []

        def spy(name, args):
            if name == "scoped_search":
                seen.append(args.get("include"))
            return {"content": [{"type": "text", "text": "lib.py:1: def one_helper"}]}

        with patch("tokensafe.mcp_server.handle_tool_call", spy):
            row = eval_harness.run_task(SearchClient(), dict(TASK), arm, self.repo, 4, 1.0)
        self.assertTrue(row["solved"], row)
        self.assertEqual(len(seen), 1)
        return seen[0]

    def test_skeletons_are_opt_in_for_the_shipped_arms_and_forced_in_skel(self):
        self.assertIsNone(self._search_args("default"))
        self.assertIsNone(self._search_args("lean"))
        self.assertEqual(self._search_args("default+skel"), "skeleton")

    def test_the_skel_arm_never_decides_a_budget(self):
        # An experimental arm does not decide the budgets; its own comparison is reported.
        rows = []
        for arm, per_call in (("plain", 900.0), ("default", 1200.0), ("default+skel", 9900.0)):
            rows.append({
                "arm": arm, "task": "t", "repo": "r", "solved": True, "steps": 2,
                "tool_calls": 2, "replay_share": 0.5, "cost_usd": 0.002, "wall_s": 1.0,
                "tool_ms": 10.0, "bytes_returned": 1800.0, "verify_share_of_wall": 0.05,
                "schema_share_of_input": 0.05, "bytes_per_call": per_call,
            })
        gates = {gate["metric"]: gate for gate in eval_harness.summarize(rows)["gates"]}
        self.assertNotIn("median_bytes_per_call", gates)
        self.assertTrue(gates["schema_share_of_input"]["ok"])
        self.assertIn("cost_per_solved[default+skel]", gates)


class ToolSpyClient(FakeClient):
    """Remembers the tools the arm declared to the model."""

    def __init__(self, answer):
        super().__init__(answer)
        self.tools = None

    def chat(self, messages, tools):
        if self.tools is None:
            self.tools = tools
        return super().chat(messages, tools)


def _row(arm, **overrides):
    row = {
        "arm": arm, "task": "t", "repo": "r", "solved": True, "steps": 2, "tool_calls": 2,
        "replay_share": 0.5, "cost_usd": 0.004, "wall_s": 1.0, "tool_ms": 10.0,
        "bytes_returned": 1800.0, "verify_share_of_wall": 0.05, "schema_share_of_input": 0.05,
        "bytes_per_call": 900.0,
    }
    row.update(overrides)
    return row


class TestErroredRuns(unittest.TestCase):
    def test_an_errored_run_is_counted_and_not_averaged_in(self):
        rows = [
            _row("default"),
            _row("default", error="provider HTTP 402: Insufficient Balance", solved=False,
                 cost_usd=0.0, steps=0),
        ]
        summary = eval_harness.summarize(rows)
        arm = summary["arms"]["default"]
        self.assertEqual((arm["runs"], arm["errored"], arm["solved"]), (2, 1, 1))
        # A zero from a run that never reached the model must not halve the arm's cost.
        self.assertEqual(arm["mean_usd"], 0.004)
        self.assertEqual(arm["cost_per_solved"], 0.004)
        self.assertEqual((summary["completed_runs"], summary["errored_runs"]), (1, 1))

    def test_nothing_completed_is_not_under_the_budget(self):
        rows = [
            _row("plain", error="provider HTTP 402", solved=False, cost_usd=0.0, steps=0),
            _row("default", error="provider HTTP 422", solved=False, cost_usd=0.0, steps=0),
        ]
        report = eval_harness.summarize(rows)
        self.assertEqual(report["gates"], [])
        self.assertEqual(report["completed_runs"], 0)
        verdict = eval_harness.gate_verdict(report)
        self.assertEqual(len(verdict["blocking"]), 1, verdict)
        self.assertIn("no run completed", verdict["blocking"][0])
        text = eval_harness.render_markdown(dict(report, verdict=verdict, rows=rows))
        self.assertIn("No scored run completed — nothing was measured", text)
        self.assertIn("Not evaluated", text)
        self.assertIn("BLOCKS: no run completed", text)
        self.assertNotIn("ok:", text)

    def test_a_run_of_only_smoke_tasks_has_nothing_to_score(self):
        rows = [_row("default", smoke=True, task="read")]
        report = eval_harness.summarize(rows)
        self.assertEqual(report["arms"], {})
        verdict = eval_harness.gate_verdict(report)
        self.assertEqual(verdict["blocking"], ["only smoke tasks ran: nothing to score"])
        text = eval_harness.render_markdown(dict(report, verdict=verdict, rows=rows))
        self.assertIn("Only smoke tasks ran: nothing to score.", text)
        self.assertIn("- smoke runs: 1/1 solved (not scored)", text)
        # A smoke run that errors is reported, and never counted as a scored one.
        report = eval_harness.summarize(rows + [_row("default", smoke=True, task="read2", error="HTTP 500")])
        self.assertEqual((report["smoke_runs"], report["smoke_errored"]), (2, 1))
        self.assertIn(
            "1 of 2 smoke runs did not complete",
            eval_harness.gate_verdict(dict(report, rows=rows))["warnings"],
        )

    def test_one_errored_run_blocks_the_measurement(self):
        rows = [_row("plain"), _row("default"), _row("default", error="provider HTTP 500", solved=False)]
        verdict = eval_harness.gate_verdict(eval_harness.summarize(rows))
        self.assertTrue(any("1 of 3 runs did not complete" in line for line in verdict["blocking"]), verdict)

    def test_a_shipped_arm_that_solves_nothing_blocks_an_experiment_does_not(self):
        rows = [
            _row("plain", cost_usd=0.002),
            _row("default", solved=False, steps=4),
            _row("default+skel", solved=False),
        ]
        verdict = eval_harness.gate_verdict(eval_harness.summarize(rows))
        self.assertEqual([line for line in verdict["blocking"] if "solved 0" in line], ["default solved 0 of 1"])
        self.assertTrue(any("default+skel solved 0" in line for line in verdict["warnings"]), verdict)

    def test_over_budget_and_costlier_than_plain_are_reported_not_blocking(self):
        rows = [
            _row("plain", cost_usd=0.001, schema_share_of_input=0.02),
            _row("default", cost_usd=0.004, schema_share_of_input=0.31),
        ]
        verdict = eval_harness.gate_verdict(eval_harness.summarize(rows))
        self.assertEqual(verdict["blocking"], [])
        self.assertTrue(any(line.startswith("schema_share_of_input = 0.31 over 0.15") for line in verdict["warnings"]), verdict)
        self.assertTrue(any(line.startswith("cost_per_solved[default] = 0.004 over 0.001") for line in verdict["warnings"]), verdict)
        self.assertEqual(eval_harness.gate_verdict({})["blocking"], ["no task ran"])


class _ProviderStub(http.server.BaseHTTPRequestHandler):
    """Enough of the chat-completions endpoint to run the CLI with no network.

    It keeps the provider's own body check: a tool without `type` is a 422.
    """
    status = 402
    requests = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).requests.append(body)
        if any("type" not in tool for tool in body.get("tools") or []):
            status, payload = 422, {"error": {"message": "Failed to deserialize the JSON body into the target type: tools[0]: missing field `type`"}}
        elif type(self).status != 200:
            status, payload = type(self).status, {"error": {"message": "Insufficient Balance", "type": "insufficient_balance_error"}}
        else:
            usage = {"prompt_tokens": 9000, "completion_tokens": 10, "prompt_cache_hit_tokens": 0}
            last = (body.get("messages") or [{}])[-1]
            if last.get("role") == "tool":
                message = {"role": "assistant", "content": "done"}
            else:
                message = {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {
                    "name": "write_answer", "arguments": json.dumps({"content": "one_helper in lib.py"})}}]}
            status, payload = 200, {"choices": [{"message": message}], "usage": usage}
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class TestCliEndToEnd(unittest.TestCase):
    """The real `tokensafe eval` against a local provider: exit code, publish, body."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ProviderStub)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        self.repo = os.path.join(self._tmp.name, "repo")
        os.makedirs(self.repo)
        with open(os.path.join(self.repo, "lib.py"), "w", encoding="utf-8") as handle:
            handle.write("def one_helper():\n    return 1\n")
        self.tasks = os.path.join(self._tmp.name, "tasks.json")
        with open(self.tasks, "w", encoding="utf-8") as handle:
            json.dump({"tasks": [TASK]}, handle)
        self.publish_dir = os.path.join(self._tmp.name, "docs", "eval")

    def _eval(self, status):
        _ProviderStub.status = status
        _ProviderStub.requests = []
        env = dict(
            os.environ,
            DEEPSEEK_API_KEY="test-key",
            DEEPSEEK_BASE_URL=f"http://127.0.0.1:{self.port}",
            TOKENSAFE_DATA_DIR=os.path.join(self._tmp.name, "data"),
            TOKENSAFE_TELEMETRY_DISABLED="1",
        )
        env.pop("TOKENSAFE_MCP_PROFILE", None)
        proc = subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "eval", "--tasks", self.tasks,
             "--repo", self.repo, "--arms", "default", "--runs", "1",
             "--publish", "--publish-dir", self.publish_dir, "--json"],
            cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=180,
        )
        # stdout is the report; anything printed around it is not part of it.
        start = next(i for i, line in enumerate(proc.stdout.splitlines()) if line == "{")
        return proc, json.JSONDecoder().raw_decode("\n".join(proc.stdout.splitlines()[start:]))[0]

    def test_a_refused_request_is_a_failed_run_that_is_not_published(self):
        proc, report = self._eval(402)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("HTTP 402", report["rows"][0]["error"])
        self.assertTrue(report["verdict"]["blocking"])
        self.assertIn("not published", proc.stderr)
        self.assertFalse(os.path.exists(self.publish_dir))
        # It reached the balance check, so the body had passed the shape check.
        tools = _ProviderStub.requests[0]["tools"]
        self.assertEqual({tool["type"] for tool in tools}, {"function"})

    def test_a_completed_run_exits_zero_and_publishes(self):
        proc, report = self._eval(200)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["verdict"]["blocking"], [])
        self.assertEqual(report["arms"]["default"]["solved"], 1)
        with open(os.path.join(self.publish_dir, "latest.md"), encoding="utf-8") as handle:
            self.assertIn("| solved | 1 |", handle.read())

    def test_a_rule_variant_is_named_by_the_flag(self):
        variant = os.path.join(tempfile.mkdtemp(prefix="ts_eval_rule_cli_"), "v2.txt")
        with open(variant, "w", encoding="utf-8") as handle:
            handle.write("RULE TEXT v2")
        env = dict(os.environ, DEEPSEEK_API_KEY="test-key", TOKENSAFE_TELEMETRY_DISABLED="1")
        proc = subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "eval", "--tasks", self.tasks,
             "--repo", self.repo, "--arms", "default+rule@v2",
             "--rule", f"v2={variant}", "--dry-run"],
            cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("v2", json.loads(proc.stdout)["rules"])

    def test_a_misspelled_arm_stops_before_the_provider_is_called(self):
        _ProviderStub.status = 200
        _ProviderStub.requests = []
        env = dict(os.environ, DEEPSEEK_API_KEY="test-key", TOKENSAFE_TELEMETRY_DISABLED="1")
        proc = subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "eval", "--tasks", self.tasks,
             "--repo", self.repo, "--arms", "plain,defualt", "--dry-run"],
            cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("unknown arm(s) defualt", proc.stdout + proc.stderr)
        self.assertEqual(_ProviderStub.requests, [])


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


class RuleArmTest(unittest.TestCase):
    """The `+rule` modifier: a host's protocol text as a costed arm."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        with open(os.path.join(self.repo, "lib.py"), "w", encoding="utf-8") as handle:
            handle.write("def one_helper():\n    return 1\n")
        self._saved = os.environ.get("TOKENSAFE_DATA_DIR")
        self.data_dir = tempfile.mkdtemp(prefix="ts_eval_rule_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data_dir, ignore_errors=True))
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._saved

    def test_parse_arm_reads_profiles_and_modifiers(self):
        self.assertEqual(eval_harness.parse_arm("default"), ("default", {"skel": False, "rule": None}))
        self.assertEqual(eval_harness.parse_arm("lean+rule")[1]["rule"], "")
        self.assertEqual(eval_harness.parse_arm("lean+rule@v2")[1]["rule"], "v2")
        self.assertTrue(eval_harness.parse_arm("default+skel+rule")[1]["skel"])
        self.assertFalse(eval_harness.parse_arm("plain+rule")[1]["skel"])
        for bad in ("bogus", "plain+skel", "default+fast", "default+rule@",
                    "default+rule+rule@v2"):
            with self.assertRaises(ValueError, msg=bad):
                eval_harness.parse_arm(bad)
            self.assertFalse(eval_harness.is_valid_arm(bad))

    def test_a_rule_arm_sends_the_text_and_records_its_size(self):
        seen = {}

        class Spy(FakeClient):
            def chat(self, messages, tools):
                seen.setdefault("system", messages[0]["content"])
                return super().chat(messages, tools)

        report = eval_harness.run_matrix(
            [TASK], ["default+rule@v2"], self.repo, Spy("one_helper in lib.py"),
            runs=1, max_steps=3, budget_usd=1.0, rules={"v2": "RULE TEXT v2"},
        )
        row = report["rows"][0]
        self.assertEqual(row["rule"], "v2")
        self.assertGreater(row["rule_tokens"], 0)
        self.assertIn("RULE TEXT v2", seen["system"])
        summary = report["arms"]["default+rule@v2"]
        for key in ("calls_per_solved", "output_tokens_per_solved",
                    "cached_tokens_per_solved", "cache_hit_pct"):
            self.assertIn(key, summary)
        self.assertIsNotNone(summary["calls_per_solved"])

    def test_an_unruled_arm_sends_no_rule_text(self):
        seen = {}

        class Spy(FakeClient):
            def chat(self, messages, tools):
                seen.setdefault("system", messages[0]["content"])
                return super().chat(messages, tools)

        report = eval_harness.run_matrix(
            [TASK], ["lean"], self.repo, Spy("one_helper in lib.py"),
            runs=1, max_steps=3, budget_usd=1.0,
        )
        row = report["rows"][0]
        self.assertIsNone(row["rule"])
        self.assertEqual(row["rule_tokens"], 0)
        self.assertEqual(seen["system"], eval_harness.SYSTEM_PROMPT)

    def test_a_missing_rule_name_is_an_error(self):
        with self.assertRaises(ValueError):
            eval_harness.run_matrix(
                [TASK], ["lean+rule@nope"], self.repo, FakeClient("one_helper in lib.py"),
                runs=1, max_steps=2, rules={"v2": "text"},
            )

    def test_shipped_rule_is_always_available_by_name(self):
        mapping = eval_harness.rule_map({"v2": "text"})
        self.assertIn("shipped", mapping)
        self.assertIn("v2", mapping)
        self.assertEqual(mapping[""], "text")

    def test_a_worse_variant_is_reported_against_the_unnamed_rule(self):
        report = {
            "arms": {
                "default+rule": {
                    "arm": "default+rule", "repo": "r", "runs": 2, "errored": 0, "solved": 2,
                    "calls_per_solved": 3.0, "cost_per_solved": 0.002,
                },
                "default+rule@v2": {
                    "arm": "default+rule@v2", "repo": "r", "runs": 2, "errored": 0, "solved": 1,
                    "calls_per_solved": 4.0, "cost_per_solved": 0.003,
                },
            },
            "completed_runs": 2, "errored_runs": 0, "smoke_runs": 0,
        }
        warnings = " ".join(eval_harness.gate_verdict(report)["warnings"])
        self.assertIn("rule variant [default+rule@v2]", warnings)
        self.assertIn("calls_per_solved", warnings)
        self.assertIn("solved 1 of 2", warnings)

    def test_the_rule_cost_is_reported_against_no_rule(self):
        report = {
            "arms": {
                "lean": {
                    "arm": "lean", "repo": "r", "runs": 2, "errored": 0, "solved": 2,
                    "calls_per_solved": 2.0, "cost_per_solved": 0.001,
                },
                "lean+rule": {
                    "arm": "lean+rule", "repo": "r", "runs": 2, "errored": 0, "solved": 2,
                    "calls_per_solved": 3.0, "cost_per_solved": 0.002,
                },
            },
            "completed_runs": 2, "errored_runs": 0, "smoke_runs": 0,
        }
        warnings = " ".join(eval_harness.gate_verdict(report)["warnings"])
        self.assertIn("rule cost [lean+rule]", warnings)
        self.assertIn("calls_per_solved 3.0 against 2.0", warnings)


if __name__ == "__main__":
    unittest.main()
