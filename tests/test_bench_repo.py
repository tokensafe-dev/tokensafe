"""`tokensafe bench --repo DIR --tasks FILE --dry-run` and the delta table."""

import contextlib
import io
import json
import os
import tempfile
import unittest

from tokensafe.cli import main
from tokensafe.eval_harness import render_delta_table


def _run(argv):
    buf = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, buf.getvalue()


class BenchRepoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_bench_repo_")
        self.tasks = os.path.join(self.tmp, "tasks.json")
        with open(self.tasks, "w", encoding="utf-8") as handle:
            json.dump({"tasks": [
                {"id": "t1", "prompt": "read x", "oracle": [{"name": "a", "regex": "x"}]},
                {"id": "t2", "prompt": "read y", "oracle": [{"name": "b", "regex": "y"}]},
            ]}, handle)

    def test_dry_run_prints_the_plan_without_a_provider(self):
        code, out = _run(["bench", "--repo", self.tmp, "--tasks", self.tasks,
                          "--arms", "plain,default", "--dry-run"])
        self.assertEqual(code, 0, out)
        plan = json.loads(out)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["repo"], os.path.abspath(self.tmp))
        self.assertEqual(plan["tasks"], ["t1", "t2"])
        self.assertEqual(plan["arms"], ["plain", "default"])
        self.assertIn("no provider call", plan["note"])

    def test_unknown_arm_exits_with_the_arm_list(self):
        code, out = _run(["bench", "--repo", self.tmp, "--tasks", self.tasks,
                          "--arms", "plain,bogus", "--dry-run"])
        self.assertEqual(code, 1)
        self.assertIn("unknown arm", out)
        self.assertIn("default", out)

    def test_missing_tasks_file_exits_with_a_hint(self):
        code, out = _run(["bench", "--repo", self.tmp, "--tasks",
                          os.path.join(self.tmp, "nope.json"), "--dry-run"])
        self.assertEqual(code, 1)
        self.assertIn("--tasks", out)


class DeltaTableTest(unittest.TestCase):
    def test_delta_against_plain_marks_direction(self):
        report = {"arms": {
            "plain": {"arm": "plain", "calls_per_solved": 10.0, "cache_hit_pct": 40.0},
            "default": {"arm": "default", "calls_per_solved": 8.0, "cache_hit_pct": 55.0},
            "lean": {"arm": "lean", "calls_per_solved": 12.0, "cache_hit_pct": 30.0},
        }}
        text = render_delta_table(report)
        self.assertIn("## Delta vs plain", text)
        # Fewer calls and higher hit rate are both improvements.
        self.assertIn("| default | model calls / solved | 8.0 | 10.0 | -2.0 | yes |", text)
        self.assertIn("| default | cache hit % | 55.0 | 40.0 | +15.0 | yes |", text)
        self.assertIn("| lean | model calls / solved | 12.0 | 10.0 | +2.0 | no |", text)
        self.assertNotIn("\n| plain |", text)

    def test_no_arms_means_empty_table(self):
        self.assertEqual(render_delta_table({"arms": {}}), "")


if __name__ == "__main__":
    unittest.main()
