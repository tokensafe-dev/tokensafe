"""Tests for v5.26.0 Phase 1: Deterministic Ingress Tail Compaction & Superseded Read Collapse."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.burn_monitor import plan_epoch_rollover
from tokensafe.proxy_pkg.ingress_compactor import (
    compact_ingress_tool_results,
    reset_ingress_cache,
)
from tokensafe.result_ledger import collapse_superseded_reads, _compact_command_result, _compact_generic_result


def _make_pair(cid: str, name: str, args: dict, content: str):
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": cid,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        },
        {"role": "tool", "tool_call_id": cid, "content": content},
    ]


class Phase1IngressCompactorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_p1_")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.tmp,
                "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
                "TOKENSAFE_TESTS": "1",
                "TOKENSAFE_PROXY_INGRESS_COMPACT": "1",
                "TOKENSAFE_SUPERSEDED_READ_COLLAPSE": "1",
            },
        )
        self._env.start()
        reset_ingress_cache()
        self.addCleanup(self._env.stop)
        self.addCleanup(reset_ingress_cache)

    def test_json_tabular_compaction_and_byte_stable_replay(self):
        rows = [
            {
                "id": i,
                "title": f"Issue number {i} in repository",
                "state": "open",
                "author": {"login": f"user{i}", "role": "member", "type": "User"},
                "repository_url": "https://api.github.com/repos/org/example-repo",
                "empty_field": None,
            }
            for i in range(25)
        ]
        raw = json.dumps({"total": 25, "items": rows}, indent=2)
        msgs = [{"role": "user", "content": "list issues"}] + _make_pair("c1", "github_list_issues", {}, raw)

        out1, st1 = compact_ingress_tool_results(msgs, record_metrics=False)
        self.assertEqual(st1["compacted"], 1)
        self.assertGreater(st1["saved_tokens"], 200)
        self.assertIn("json_tabular", st1["reducers"])
        compacted_once = out1[-1]["content"]
        self.assertIn("run_helper(action=\"expand\"", compacted_once)

        # Replay raw history with frozen_from covering idx=2 -> MUST replay cached string byte-identically
        msgs2 = [{"role": "user", "content": "list issues"}] + _make_pair("c1", "github_list_issues", {}, raw)
        msgs2.append({"role": "assistant", "content": "checked"})
        msgs2.append({"role": "user", "content": "summarize"})
        out2, st2 = compact_ingress_tool_results(msgs2, frozen_from=3, record_metrics=False)
        self.assertEqual(st2["compacted"], 0)
        self.assertEqual(st2["replayed"], 1)
        self.assertEqual(out2[2]["content"], compacted_once)

    def test_frozen_from_blocks_cache_miss_mutation(self):
        rows = [{"id": i, "name": f"row_{i}", "status": "active", "notes": "repeated verbose text " * 5} for i in range(20)]
        raw = json.dumps({"data": rows}, indent=2)
        msgs = [{"role": "user", "content": "go"}] + _make_pair("c_frozen", "sql_query", {}, raw)
        out, st = compact_ingress_tool_results(msgs, frozen_from=3, record_metrics=False)
        self.assertEqual(st["compacted"], 0)
        self.assertEqual(st["replayed"], 0)
        self.assertEqual(out[2]["content"], raw)

    def test_dom_compactor_fires_at_ingress(self):
        lines = ["- RootWebArea [ref=r1]:"]
        for i in range(30):
            lines.append(f"  - generic [ref=g{i}]:")
            lines.append(f"  - listitem [ref=li{i}]: Product item {i} — Available now in catalog")
        lines.append("  - button [ref=save]: Save changes")
        raw = "\n".join(lines)
        msgs = [{"role": "user", "content": "inspect dom"}] + _make_pair("c_dom", "browser_snapshot", {}, raw)
        out, st = compact_ingress_tool_results(msgs, record_metrics=False)
        self.assertEqual(st["compacted"], 1)
        self.assertIn("dom_compactor", st["reducers"])
        self.assertIn("Save changes", out[-1]["content"])

    def test_test_failure_compactor_fires_at_ingress(self):
        blocks = [
            "============================= test session starts ==============================",
            "=================================== FAILURES ===================================",
        ]
        for i in range(12):
            blocks.append(f"____________________________ test_case_{i} ____________________________")
            blocks.append("    def test_case():")
            blocks.append("        assert compute_total(10) == 20")
            blocks.append("  File \"/usr/lib/python3.12/site-packages/pytest/runner.py\", line 100, in call")
            blocks.append("  File \"/usr/lib/python3.12/site-packages/pytest/runner.py\", line 110, in run")
            blocks.append("  File \"/usr/lib/python3.12/site-packages/pluggy/_manager.py\", line 50, in hook")
            blocks.append("  File \"/app/billing/calc.py\", line 42, in compute_total")
            blocks.append("E   AssertionError: expected 20 got 15")
        blocks.append("=========================== short test summary info ============================")
        for i in range(12):
            blocks.append(f"FAILED tests/test_calc.py::test_case_{i} - AssertionError: expected 20 got 15")
        raw = "\n".join(blocks)
        msgs = [{"role": "user", "content": "run tests"}] + _make_pair("c_tf", "Bash", {"command": "pytest"}, raw)
        out, st = compact_ingress_tool_results(msgs, record_metrics=False)
        self.assertEqual(st["compacted"], 1)
        self.assertIn("test_failure", st["reducers"])
        self.assertIn("AssertionError", out[-1]["content"])

    def test_native_read_skeletonizes_large_python_file(self):
        funcs = []
        for i in range(60):
            funcs.append(f"def helper_{i}(x: int, y: int) -> int:")
            funcs.append(f'    """Compute helper {i}."""')
            for j in range(6):
                funcs.append(f"    v{j} = (x + {j}) * (y + {i})")
            funcs.append("    return v0 + v1 + v2 + v3 + v4 + v5")
            funcs.append("")
        raw = "\n".join(funcs)
        msgs = [{"role": "user", "content": "read file"}] + _make_pair("c_rd", "Read", {"file_path": "/repo/big.py"}, raw)
        out, st = compact_ingress_tool_results(msgs, record_metrics=False)
        self.assertEqual(st["compacted"], 1)
        self.assertIn("ast_skeleton", st["reducers"])
        self.assertIn("def helper_0", out[-1]["content"])
        self.assertNotIn("v4 = (x + 4)", out[-1]["content"])

    def test_kill_switch_disables_ingress(self):
        rows = [{"id": i, "k": "value " * 10} for i in range(25)]
        raw = json.dumps({"items": rows}, indent=2)
        msgs = [{"role": "user", "content": "go"}] + _make_pair("c_off", "fetch", {}, raw)
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_INGRESS_COMPACT": "0"}):
            out, st = compact_ingress_tool_results(msgs, record_metrics=False)
        self.assertEqual(st["compacted"], 0)
        self.assertEqual(out[-1]["content"], raw)

    def test_result_ledger_uses_new_reducers(self):
        rows = [{"id": i, "name": f"n{i}", "desc": "repeated payload text " * 6} for i in range(15)]
        raw_json = json.dumps(rows, indent=2)
        comp = _compact_generic_result(raw_json)
        self.assertIsNotNone(comp)
        self.assertIn("[TokenSafe JSON Table:", comp)

        lint = "\n".join(f"src/file_{i}.ts:{i}:1  error  Unused variable x{i}  no-unused-vars" for i in range(25))
        comp_cmd = _compact_command_result(lint)
        self.assertIsNotNone(comp_cmd)
        self.assertIn("no-unused-vars", comp_cmd)

    def test_collapse_superseded_reads_and_epoch_rollover(self):
        big_v1 = ("x = 1\n" * 400)
        big_v2 = ("x = 2\n" * 400)
        msgs = [{"role": "user", "content": "edit foo"}]
        msgs += _make_pair("r1", "read_file", {"path": "src/foo.py"}, big_v1)
        msgs += _make_pair("e1", "edit_file", {"path": "src/foo.py"}, "ok")
        msgs += _make_pair("r2", "read_file", {"path": "src/foo.py"}, big_v2)
        msgs += [{"role": "assistant", "content": "done"}, {"role": "user", "content": "check"}, {"role": "assistant", "content": "ok"}]

        out, st = collapse_superseded_reads(msgs, keep_recent=2, record_metrics=False)
        self.assertEqual(st["collapsed"], 1)
        self.assertIn("superseded read of src/foo.py", out[2]["content"])
        self.assertEqual(out[6]["content"], big_v2)

        # Verify plan_epoch_rollover picks up superseded reads in cold cache
        msgs2 = [{"role": "user", "content": "edit foo"}]
        msgs2 += _make_pair("r1", "read_file", {"path": "src/foo.py"}, big_v1)
        msgs2 += _make_pair("e1", "edit_file", {"path": "src/foo.py"}, "ok")
        msgs2 += _make_pair("r2", "read_file", {"path": "src/foo.py"}, big_v2)
        msgs2 += [{"role": "assistant", "content": "done"}, {"role": "user", "content": "check"}, {"role": "assistant", "content": "ok"}]
        ep_out, ep_meta = plan_epoch_rollover(msgs2, cache_warm=False)
        self.assertTrue(ep_meta.get("applied"))
        self.assertIn("superseded_reads", ep_meta.get("breakdown", {}))
        self.assertIn("superseded read of src/foo.py", ep_out[2]["content"])


if __name__ == "__main__":
    unittest.main()
