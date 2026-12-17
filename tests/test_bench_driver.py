"""Tests for the measured benchmark harness (no network, no API key needed)."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.bench import go_target, react_target
from tokensafe.bench.driver import PRICES, Usage, resolve_api_key
from tokensafe.bench.runner import render_markdown, summarize


class TestUsageAccounting(unittest.TestCase):
    def test_cost_splits_cache_hit_and_miss(self):
        usage = Usage()
        usage.add({
            "prompt_tokens": 1_000_000,
            "prompt_cache_hit_tokens": 750_000,
            "completion_tokens": 100_000,
        })
        price = PRICES["deepseek-chat"]
        expected = round(
            (250_000 / 1_000_000) * price["input_miss"]
            + (750_000 / 1_000_000) * price["input_hit"]
            + (100_000 / 1_000_000) * price["output"],
            6,
        )
        self.assertEqual(usage.cache_miss_tokens, 250_000)
        self.assertEqual(usage.usd("deepseek-chat"), expected)
        payload = usage.as_dict("deepseek-chat")
        self.assertEqual(payload["calls"], 1)
        self.assertEqual(payload["input_tokens"], 1_000_000)


class TestKeyResolution(unittest.TestCase):
    def test_env_wins(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "env-key"}):
            self.assertEqual(resolve_api_key(), "env-key")

    def test_falls_back_to_tokensafe_config(self):
        home = tempfile.mkdtemp(prefix="tokensafe_bench_home_")
        try:
            data = os.path.join(home, ".tokensafe", "data")
            os.makedirs(data)
            with open(os.path.join(data, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"deepseek_api_key": "cfg-key"}, f)
            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "", "HOME": home}):
                self.assertEqual(resolve_api_key(), "cfg-key")
        finally:
            shutil.rmtree(home, ignore_errors=True)


class TestReportRendering(unittest.TestCase):
    def test_markdown_labels_measured_and_aggregates(self):
        report = {
            "model": "deepseek-chat",
            "runs": 1,
            "budget_usd": 0.3,
            "spent_usd": 0.01,
            "generated_at": "2026-11-26T00:00:00Z",
            "aborted": None,
            "results": [
                {
                    "arm": "baseline", "task": "t1", "run": 1, "solved": True,
                    "oracle_before": {"passed": 11}, "oracle_after": {"passed": 12},
                    "stop_reason": "solved", "steps": [{"index": 1}],
                    "usage": {"input_tokens": 100, "output_tokens": 20, "usd": 0.001},
                },
                {
                    "arm": "oumv", "task": "t1", "run": 1, "solved": False,
                    "oracle_before": {"passed": 11}, "oracle_after": {"passed": 11},
                    "stop_reason": "max_steps", "steps": [{"index": 1}, {"index": 2}],
                    "usage": {"input_tokens": 200, "output_tokens": 30, "usd": 0.002},
                },
            ],
        }
        rows = {row["arm"]: row for row in summarize(report)}
        self.assertEqual(rows["baseline"]["solved"], 1)
        self.assertEqual(rows["oumv"]["solved"], 0)
        self.assertEqual(rows["oumv"]["steps"], 2)
        markdown = render_markdown(report)
        self.assertIn("measured", markdown.lower())
        self.assertIn("| `baseline` | 1 | 1/1 |", markdown)

    def test_output_per_solved_and_per_call_are_reported(self):
        report = {
            "target": "go",
            "model": "deepseek-chat",
            "runs": 2,
            "budget_usd": 1.0,
            "spent_usd": 0.01,
            "generated_at": "2026-11-30T00:00:00Z",
            "aborted": None,
            "results": [
                {
                    "arm": "baseline", "task": "t1", "run": 1, "solved": True,
                    "steps": [{"index": 1}],
                    "usage": {"input_tokens": 100, "output_tokens": 20, "calls": 2,
                              "reasoning_tokens": 10, "usd": 0.001},
                },
                {
                    "arm": "baseline", "task": "t1", "run": 2, "solved": False,
                    "steps": [{"index": 1}],
                    "usage": {"input_tokens": 50, "output_tokens": 40, "calls": 2,
                              "reasoning_tokens": 0, "usd": 0.001},
                },
            ],
        }
        rows = {row["arm"]: row for row in summarize(report)}
        self.assertEqual(rows["baseline"]["output_per_call"], 15.0)
        self.assertEqual(rows["baseline"]["output_per_solved"], 20.0)
        self.assertEqual(rows["baseline"]["reasoning_per_solved"], 10.0)
        self.assertEqual(rows["baseline"]["reasoning_per_call"], 2.5)
        self.assertEqual(rows["baseline"]["reasoning_share_pct"], 16.7)
        markdown = render_markdown(report)
        self.assertIn("Output / call", markdown)
        self.assertIn("Output / solved", markdown)
        self.assertIn("Reasoning / call", markdown)

    def test_reasoning_effort_and_max_tokens_land_in_request_body(self):
        from tokensafe.bench.driver import DeepSeekClient

        with patch.dict(os.environ, {
            "DEEPSEEK_API_KEY": "test-key",
            "TOKENSAFE_BENCH_REASONING_EFFORT": "low",
            "TOKENSAFE_BENCH_MAX_TOKENS": "2048",
        }):
            client = DeepSeekClient(model="deepseek-chat")
            body = client.build_body([{"role": "user", "content": "hi"}], None)
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertEqual(body["max_tokens"], 2048)

    def test_no_effort_knob_leaves_body_clean(self):
        from tokensafe.bench.driver import DeepSeekClient

        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}, clear=False):
            os.environ.pop("TOKENSAFE_BENCH_REASONING_EFFORT", None)
            os.environ.pop("TOKENSAFE_BENCH_MAX_TOKENS", None)
            client = DeepSeekClient(model="deepseek-chat")
            body = client.build_body([{"role": "user", "content": "hi"}], None)
        self.assertNotIn("reasoning_effort", body)
        self.assertNotIn("max_tokens", body)

    def test_missing_reasoning_is_unknown_not_zero(self):
        report = {
            "target": "go",
            "model": "deepseek-chat",
            "runs": 1,
            "budget_usd": 1.0,
            "spent_usd": 0.01,
            "generated_at": "2026-11-30T00:00:00Z",
            "aborted": None,
            "results": [{
                "arm": "baseline", "task": "t1", "run": 1, "solved": True,
                "steps": [{"index": 1}],
                "usage": {"input_tokens": 100, "output_tokens": 20, "calls": 2, "usd": 0.001},
            }],
        }
        rows = {row["arm"]: row for row in summarize(report)}
        self.assertIsNone(rows["baseline"]["reasoning_per_call"])
        self.assertIsNone(rows["baseline"]["reasoning_share_pct"])
        markdown = render_markdown(report)
        self.assertIn("| — |", markdown)


@unittest.skipUnless(shutil.which("npx") and react_target.PACKAGE.is_dir(), "node/npx or benchmark package missing")
class TestReactTargetBreaks(unittest.TestCase):
    """The React sandbox must be genuinely React and genuinely broken per task."""

    def test_each_react_task_fails_the_oracle(self):
        for task_id in react_target.TASKS:
            with self.subTest(task=task_id):
                ws = react_target.ReactWorkspace(task_id)
                try:
                    passed, failed, status = ws.oracle()
                    self.assertLess(passed, 12, f"{task_id} is not broken: {passed}/12 {status}")
                    self.assertTrue(failed, f"{task_id} produced no failing assertion ids")
                finally:
                    ws.cleanup()


@unittest.skipUnless(shutil.which("go") and go_target.GO_ROOT.is_dir(), "go toolchain or module missing")
class TestGoTargetBreaks(unittest.TestCase):
    """Every task must start broken — otherwise it measures nothing."""

    def test_each_task_fails_the_oracle_before_the_agent_runs(self):
        for task_id in go_target.TASKS:
            with self.subTest(task=task_id):
                ws = go_target.GoWorkspace(task_id)
                try:
                    passed, failed, status = ws.oracle()
                    self.assertLess(passed, 12, f"{task_id} is not broken: {passed}/12")
                    self.assertTrue(failed, f"{task_id} produced no failing assertion ids")
                finally:
                    ws.cleanup()

    def test_oumv_tools_see_the_sandbox(self):
        ws = go_target.GoWorkspace("order-conflict-status")
        try:
            surface = ws.oumv("oumv/observe", {"level": "L1"})
            paths = [e["path"] for e in surface["data"]["endpoints"]]
            self.assertIn("/api/products", paths)
            source = ws.oumv("oumv/getSource", {"path": go_target.SANDBOX_FILE})
            self.assertTrue(source["version"].startswith("sha256:"))
            verify = ws.oumv("oumv/verify", {"target": "POST /api/products", "payload": {"id": 1}})
            self.assertIn(verify.get("status"), ("passed", "failed"))
            self.assertIn("checked", verify.get("scope", {}))
        finally:
            ws.cleanup()

    def test_l3_resolves_an_endpoint_to_its_handler(self):
        ws = go_target.GoWorkspace("product-create-status")
        try:
            result = ws.oumv("oumv/observe", {"level": "L3", "target": "POST /api/products"})
            self.assertNotIn("error", result)
            data = result["data"]
            self.assertEqual(data["path"], go_target.SANDBOX_FILE)
            self.assertIn('r.POST("/api/products"', data["source"])
            self.assertIn("StatusOK", data["source"])
            self.assertTrue(data["version"].startswith("sha256:"))
        finally:
            ws.cleanup()

    def test_verify_sees_edits_made_in_the_workspace(self):
        """The runtime must serve the edited code, not a binary built from the pristine app."""
        from pathlib import Path

        ws = go_target.GoWorkspace("product-create-status")
        try:
            before = ws.oumv("oumv/verify", {"target": "POST /api/products", "payload": {"title": "x", "price": 1}})
            self.assertEqual(before.get("statusCode"), 200)
            source = ws.oumv("oumv/getSource", {"path": go_target.SANDBOX_FILE})
            full = Path(ws.dir, go_target.SANDBOX_FILE).read_text(encoding="utf-8")
            fixed = full.replace("c.JSON(http.StatusOK, p)", "c.JSON(http.StatusCreated, p)")
            applied = ws.oumv(
                "oumv/applyEdit",
                {"path": go_target.SANDBOX_FILE, "replacement": fixed, "expectedVersion": source["version"]},
            )
            self.assertEqual(applied.get("status"), "APPLIED")
            after = ws.oumv("oumv/verify", {"target": "POST /api/products", "payload": {"title": "x", "price": 1}})
            self.assertEqual(after.get("statusCode"), 201)
        finally:
            ws.cleanup()

    def test_build_arm_supplies_prompt_schemas_and_dispatcher_for_every_arm(self):
        """A schema the model sees must always be a tool the dispatcher can run — the
        first version shadowed the `registry` helper and only the tokensafe arm worked."""
        from tokensafe.bench import go_target as g
        ws = g.GoWorkspace("product-create-status")
        try:
            for arm in ("baseline", "baseline-parity", "tokensafe", "oumv"):
                system, tools, dispatcher = g.build_arm(ws, arm)
                self.assertGreater(len(system), 100)
                self.assertTrue(tools)
                seen = {t["function"]["name"] for t in tools}
                missing = seen - set(dispatcher)
                self.assertFalse(missing, f"{arm}: {missing} advertised but not dispatchable")
            # parity arm carries the workflow prompt but only the bare toolset
            base_sys, base_tools, _ = g.build_arm(ws, "baseline")
            par_sys, par_tools, _ = g.build_arm(ws, "baseline-parity")
            self.assertNotEqual(base_sys, par_sys)
            self.assertEqual(par_tools, base_tools)
        finally:
            ws.cleanup()

    def test_each_run_gets_its_own_mcp_session(self):
        """A constant clientInfo.name made run 2 inherit run 1's dedup/pointer state."""
        from pathlib import Path
        from tokensafe.bench.tokensafe_mcp import _client_name
        self.assertNotEqual(_client_name(Path("/tmp/run-a")), _client_name(Path("/tmp/run-b")))
        self.assertEqual(_client_name(Path("/tmp/run-a")), _client_name(Path("/tmp/run-a")))
        self.assertLessEqual(len(_client_name(Path("/tmp/run-a"))), 30)


class TestStepEvidence(unittest.TestCase):
    """Matrix v6 could not explain an abandoned session: the artifact kept tool names
    and result sizes but not the arguments or the error codes. Both are bounded."""

    class _Client:
        model = "deepseek-chat"
        temperature = 0.0

        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools=None):
            self.calls += 1
            if self.calls == 1:
                return {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "1",
                            "function": {
                                "name": "boom",
                                "arguments": json.dumps({"path": "x" * 400}),
                            },
                        },
                        {
                            "id": "2",
                            "function": {"name": "code_error", "arguments": "{}"},
                        },
                    ],
                }, {"prompt_tokens": 1, "completion_tokens": 1}
            return {"role": "assistant", "content": "done"}, {"prompt_tokens": 1, "completion_tokens": 1}

    def test_arguments_and_error_codes_are_recorded_and_bounded(self):
        from tokensafe.bench.driver import run_agent

        def boom(**kwargs):
            raise RuntimeError("nope")

        def code_error(**kwargs):
            return {"error": {"code": -32009, "message": "RESOURCE_NOT_FOUND"}}

        result = run_agent(
            client=self._Client(),
            system_prompt="s",
            task_prompt="t",
            tools=[],
            registry={"boom": boom, "code_error": code_error},
        )
        step = result["steps"][0]
        self.assertEqual(step["tools"], ["boom", "code_error"])
        self.assertEqual(len(step["tool_args"]), 2)
        self.assertLessEqual(len(step["tool_args"][0]), 160)
        self.assertTrue(step["tool_args"][0].startswith('{"path":'))
        self.assertEqual(step["error_codes"], ["RuntimeError: nope", "-32009"])


class TestContextTrapTasks(unittest.TestCase):
    def test_tasks_exist_and_prompt_does_not_point_at_the_handler(self):
        for task_id in ("product-price-validator", "order-stock-validator"):
            self.assertIn(task_id, go_target.TASKS)
            prompt = go_target.task_prompt(task_id)
            self.assertIn("not necessarily in the route handler", prompt)
            self.assertNotIn("Do not modify tests, the oracle, or the database package", prompt)

    @unittest.skipUnless(go_target.GO_ROOT.is_dir(), "tokensafe-backend checkout missing")
    def test_break_lands_in_shared_validator(self):
        ws = go_target.GoWorkspace("product-price-validator")
        try:
            path = os.path.join(ws.dir, "benchmark", "sandboxes", "memory_db.go")
            with open(path, "r", encoding="utf-8") as fh:
                self.assertIn("p.Price < -1000", fh.read())
        finally:
            ws.cleanup()


if __name__ == "__main__":
    unittest.main()

