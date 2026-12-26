"""The Anti-Stuck Guard as the agent actually receives it.

A PreInvocation hook puts this text into a system message, so every defect here
is a defect in the model's context: a recorded heredoc arrived as three broken
fragments, a fifty-hour-old `python3 - <<'PY'` from another session read as this
task's prior context, one dead-end was recorded once per loop iteration and ate
all three guard slots, and a test run in this checkout injected
"Tool 'Bash' stuck in 3x loop … echo hello".
"""

import os
import json
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tokensafe.mistakes import MistakesLedger, one_line


class _IsolatedLedger(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ts_guard_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="ts_guard_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        env.start()
        self.addCleanup(env.stop)
        ttl = os.environ.pop("TOKENSAFE_MISTAKE_TTL_HOURS", None)
        self.addCleanup(
            lambda: os.environ.pop("TOKENSAFE_MISTAKE_TTL_HOURS", None) if ttl is None
            else os.environ.__setitem__("TOKENSAFE_MISTAKE_TTL_HOURS", ttl)
        )

    def _record(self, summary, **kwargs):
        return MistakesLedger.record_failure(summary=summary, project_root=self.ws, **kwargs)

    def _age(self, entry, hours):
        """Rewrite an entry's timestamp in place: the ledger is JSON lines."""
        path = os.path.join(self.ws, ".tokensafe", "mistakes.jsonl")
        rows = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
        for row in rows:
            if row.get("id") == entry["id"]:
                row["timestamp"] = time.time() - hours * 3600
        with open(path, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")


class GuardFormatTest(_IsolatedLedger):
    def test_a_heredoc_command_is_recorded_on_one_line(self):
        self._record(
            "Command failed (exit 1): python3 - <<'PY'\nimport subprocess, time\nprint(1)\nPY",
            source="command_failure",
        )
        (entry,) = MistakesLedger.list_mistakes(project_root=self.ws)
        self.assertNotIn("\n", entry["summary"])
        self.assertIn("import subprocess", entry["summary"])

    def test_the_guard_is_one_line_per_dead_end(self):
        self._record(
            "Command failed (exit 127): python3 - <<'PY'\nimport urllib.request\nPY",
            source="command_failure",
        )
        guard = MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False)
        self.assertEqual(guard.count("\n"), 1, guard)  # header + exactly one entry
        self.assertNotIn("PY\n", guard)

    def test_every_entry_carries_its_age(self):
        old = self._record("Reverted change: async rewrite of the scheduler", source="git_revert")
        self._age(old, 30)
        fresh = self._record("Command failed (exit 1): pytest -q tests/test_x.py", source="command_failure")
        guard = MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False)
        self.assertIn("just now", guard)
        self.assertIn("1d ago", guard)
        self.assertIn("pytest -q tests/test_x.py", guard)
        self.assertIsNotNone(fresh)

    def test_a_counter_in_the_summary_collapses_to_one_line(self):
        self._record("smart_read_file failed 2x in a row with the same arguments", source="mcp_repeat")
        self._record("smart_read_file failed 3x in a row with the same arguments", source="mcp_repeat")
        guard = MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False)
        self.assertEqual(guard.count("smart_read_file failed"), 1, guard)

    def test_mcp_repeat_expires_with_command_ttl_and_avoids_duplicate_prefix(self):
        stale = self._record(
            "apply_edits failed 3x in a row with malformed/null payload",
            file_path="apply_edits",
            source="mcp_repeat",
        )
        self._age(stale, 15)  # well past the 2h command TTL
        self.assertIsNone(MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False))

        self._record(
            "apply_edits failed 2x in a row with malformed/null payload",
            file_path="apply_edits",
            source="mcp_repeat",
        )
        guard = MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False)
        self.assertIsNotNone(guard)
        self.assertIn("apply_edits failed 2x", guard)
        self.assertNotIn("apply_edits: apply_edits", guard)

    def test_stale_dead_ends_are_not_injected(self):
        stale = self._record("Command failed (exit 1): npm run build", source="command_failure")
        self._age(stale, 80)  # over the 72 h default
        self.assertIsNone(MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False))

    def test_the_ttl_is_configurable_and_zero_disables_it(self):
        stale = self._record("Command failed (exit 1): npm run build", source="command_failure")
        self._age(stale, 80)
        with patch.dict(os.environ, {"TOKENSAFE_MISTAKE_TTL_HOURS": "100"}):
            self.assertIn("npm run build", MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False))
        with patch.dict(os.environ, {"TOKENSAFE_MISTAKE_TTL_HOURS": "0"}):
            self.assertIn("npm run build", MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False))

    def test_a_long_command_is_cut_to_the_guard_line_budget(self):
        self._record(
            "Command failed (exit 1): " + " ".join(f"step{i}" for i in range(80)),
            source="command_failure",
        )
        guard = MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False)
        entry = guard.splitlines()[1]
        self.assertLessEqual(len(entry), MistakesLedger.GUARD_LINE_CHARS + 40)  # bullet, age, file prefix
        self.assertTrue(entry.endswith("…"), entry)

    def test_an_entry_cut_before_its_target_is_not_injected(self):
        # Legacy rows from before the empty-target filter read
        # "Tool 'Read' stuck in 300x loop with target:" — a line that tells the
        # agent nothing and costs a guard slot.
        self._record("Tool 'Read' stuck in 300x loop with target:", source="loop_detector")
        real = self._record("Command failed (exit 1): pytest -q tests/test_x.py", source="command_failure")
        guard = MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False)
        self.assertNotIn("with target:", guard)
        self.assertIn("pytest -q tests/test_x.py", guard)
        self.assertIsNotNone(real)

    def test_the_guard_stays_inside_its_total_budget(self):
        for i in range(6):
            self._record("Command failed (exit 1): " + "x" * 90 + f" #{i}", source="command_failure")
        guard = MistakesLedger.get_guard_prompt(project_root=self.ws, include_team=False)
        self.assertLessEqual(len(guard), MistakesLedger.GUARD_MAX_CHARS)


class LoopRecordingTest(_IsolatedLedger):
    def test_repeated_loop_trips_are_one_row(self):
        from tokensafe.mistakes import MistakesLedger as ledger

        for repeats in (3, 4, 5, 6):
            ledger.record_from_loop("Read", {"path": "app.py"}, repeats, project_root=self.ws)
        entries = ledger.list_mistakes(project_root=self.ws)
        self.assertEqual(len(entries), 1, entries)
        self.assertNotIn("6x", entries[0]["summary"])
        self.assertIn("app.py", entries[0]["summary"])

    def test_a_loop_without_a_target_is_not_a_dead_end(self):
        MistakesLedger.record_from_loop("Read", {}, 300, project_root=self.ws)
        self.assertEqual(MistakesLedger.list_mistakes(project_root=self.ws), [])


class PruneTest(_IsolatedLedger):
    """`mistakes prune` drops rows that cannot guide anyone, and nothing else."""

    def _ledger_path(self):
        return os.path.join(self.ws, ".tokensafe", "mistakes.jsonl")

    def _seed(self, rows):
        path = self._ledger_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return path

    def _rows(self):
        with open(self._ledger_path(), encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_a_dry_run_reports_without_touching_the_file(self):
        legacy = {"id": "a", "summary": "Tool 'Read' stuck in 300x loop with target:",
                  "timestamp": time.time(), "active": True}
        self._seed([legacy])
        before = os.stat(self._ledger_path()).st_mtime_ns
        result = MistakesLedger.prune_ledger(self._ledger_path(), dry_run=True)
        self.assertEqual(result["removed"], 1)
        self.assertTrue(result["dry_run"])
        self.assertEqual(len(self._rows()), 1)
        self.assertEqual(os.stat(self._ledger_path()).st_mtime_ns, before)

    def test_apply_drops_only_the_unactionable_rows(self):
        now = time.time()
        self._seed([
            {"id": "1", "summary": "Tool 'Read' stuck in 255x loop with target:", "timestamp": now - 50, "active": True},
            {"id": "2", "summary": "Command failed (exit 1): pytest -q tests/test_x.py", "timestamp": now - 40, "active": True},
            {"id": "3", "summary": "Tool 'Bash' stuck in a loop with the same arguments: echo hello", "timestamp": now - 30, "active": True},
            {"id": "4", "summary": "", "timestamp": now - 20, "active": True},
            {"id": "5", "summary": "Reverted change: async rewrite of the scheduler", "timestamp": now - 10, "active": True},
        ])
        result = MistakesLedger.prune_ledger(self._ledger_path(), dry_run=False)
        self.assertEqual(result["removed"], 2, result)
        self.assertEqual(result["kept"], 3)
        self.assertFalse(result["dry_run"])
        self.assertEqual([row["id"] for row in self._rows()], ["2", "3", "5"])
        # The ledger still reads back through the normal path.
        self.assertEqual(len(MistakesLedger.list_mistakes(project_root=self.ws, active_only=False)), 3)

    def test_a_second_run_is_a_no_op(self):
        self._seed([{"id": "1", "summary": "Tool 'Read' stuck in 9x loop with target:", "active": True}])
        MistakesLedger.prune_ledger(self._ledger_path(), dry_run=False)
        again = MistakesLedger.prune_ledger(self._ledger_path(), dry_run=False)
        self.assertEqual(again["removed"], 0)
        self.assertTrue(again["dry_run"], "nothing removed means nothing written")

    def test_an_unparsable_line_is_not_ours_to_delete(self):
        path = self._ledger_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('{"id": "1", "summary": "Tool \'Read\' stuck in 9x loop with target:"}\n')
            fh.write("{not json at all\n")
        result = MistakesLedger.prune_ledger(path, dry_run=False)
        self.assertEqual(result["removed"], 1)
        with open(path, encoding="utf-8") as fh:
            self.assertIn("{not json at all", fh.read())

    def test_discovery_finds_each_ledger_and_skips_vendor_dirs(self):
        for sub in ("pkg-a", os.path.join("nested", "pkg-b")):
            directory = os.path.join(self.ws, sub, ".tokensafe")
            os.makedirs(directory, exist_ok=True)
            with open(os.path.join(directory, "mistakes.jsonl"), "w", encoding="utf-8") as fh:
                fh.write('{"id": "x", "summary": "kept"}\n')
        vendored = os.path.join(self.ws, "node_modules", "dep", ".tokensafe")
        os.makedirs(vendored, exist_ok=True)
        with open(os.path.join(vendored, "mistakes.jsonl"), "w", encoding="utf-8") as fh:
            fh.write('{"id": "y", "summary": "kept"}\n')
        found = MistakesLedger.ledger_files(self.ws)
        relative = {os.path.relpath(p, self.ws) for p in found}
        self.assertIn(os.path.join("pkg-a", ".tokensafe", "mistakes.jsonl"), relative)
        self.assertIn(os.path.join("nested", "pkg-b", ".tokensafe", "mistakes.jsonl"), relative)
        self.assertFalse([p for p in relative if "node_modules" in p], relative)


class OneLineHelperTest(unittest.TestCase):
    def test_collapse_and_cap(self):
        self.assertEqual(one_line("a\n b\t c"), "a b c")
        self.assertEqual(one_line("abcdefgh", 4), "abc…")
        self.assertEqual(one_line(None), "")
        self.assertEqual(one_line("short", 0), "short")


class FailureSummaryTest(unittest.TestCase):
    def test_a_single_command_keeps_the_command_and_says_why_it_died(self):
        from hooks.post_tool_use import _failure_summary

        summary = _failure_summary(
            "cd /Users/me/projects/tokensafe-app/token",
            1,
            "cd: no such file or directory: /Users/me/projects/tokensafe-app/token\n",
        )
        self.assertIn("cd /Users/me/projects/tokensafe-app/token", summary)
        self.assertIn("no such file or directory", summary)
        self.assertNotIn("\n", summary)

    def test_a_heredoc_is_a_script_not_a_command_head(self):
        from hooks.post_tool_use import _failure_summary

        summary = _failure_summary(
            "python3 - <<'PY'\nimport urllib.request\nprint('x')\nPY",
            1,
            "Traceback (most recent call last):\n  File \"<stdin>\", line 1\n"
            "ModuleNotFoundError: No module named 'urllib3'\n",
        )
        self.assertIn("multi-line script", summary)
        self.assertIn("ModuleNotFoundError", summary)
        self.assertNotIn("import urllib.request", summary)
        self.assertNotIn("\n", summary)


class HookRecordsIntoThePayloadCwdTest(_IsolatedLedger):
    """The hook must never fall back to the hook process's own cwd."""

    def _run_hook(self, payload):
        import io
        import sys
        import hooks.post_tool_use as hook_mod

        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            hook_mod.main()

    def test_a_failed_command_lands_in_the_payload_cwd(self):
        ws = tempfile.mkdtemp(prefix="ts_hook_cwd_")
        self.addCleanup(shutil.rmtree, ws, ignore_errors=True)
        self._run_hook({
            "conversationId": "hook_cwd_1",
            "cwd": ws,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "python3 - <<'PY'\nimport nope\nPY"},
            },
            "toolResponse": {"exitCode": 1, "output": "ModuleNotFoundError: No module named 'nope'"},
        })
        ledger = os.path.join(ws, ".tokensafe", "mistakes.jsonl")
        self.assertTrue(os.path.exists(ledger), "hook did not record into the payload cwd")
        (entry,) = [json.loads(l) for l in open(ledger, encoding="utf-8") if l.strip()]
        self.assertNotIn("\n", entry["summary"])
        self.assertIn("ModuleNotFoundError", entry["summary"])
        self.assertEqual(MistakesLedger.list_mistakes(project_root=self.ws), [],
                         "the hook leaked a row into its own process cwd")

    def test_exit_code_zero_owns_a_pass_even_when_wrapped_output_says_fail(self):
        """`tokensafe wrap` prints `✗ FAIL:` and exits 0; that is a pass."""
        ws = tempfile.mkdtemp(prefix="ts_hook_exit0_")
        self.addCleanup(shutil.rmtree, ws, ignore_errors=True)
        self._run_hook({
            "conversationId": "hook_exit0_1",
            "cwd": ws,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "tokensafe wrap 'bun test'"},
            },
            "toolResponse": {"exitCode": 0, "output": "✗ FAIL: 12 failed, 9 passed in 74.83s\nCommand exited with code 0."},
        })
        ledger = os.path.join(ws, ".tokensafe", "mistakes.jsonl")
        rows = []
        if os.path.exists(ledger):
            rows = [json.loads(l) for l in open(ledger, encoding="utf-8") if l.strip()]
        self.assertEqual(rows, [], f"exit 0 recorded as a failure: {rows}")

    def test_without_an_exit_code_the_text_heuristic_still_records(self):
        ws = tempfile.mkdtemp(prefix="ts_hook_nocode_")
        self.addCleanup(shutil.rmtree, ws, ignore_errors=True)
        self._run_hook({
            "conversationId": "hook_nocode_1",
            "cwd": ws,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "pytest -q"},
            },
            "toolResponse": {"output": "FAILED (failures=2) - 3 failed, 1 passed"},
        })
        ledger = os.path.join(ws, ".tokensafe", "mistakes.jsonl")
        self.assertTrue(os.path.exists(ledger), "no-code failure text was not recorded")


class CommandFailureDetectorTest(unittest.TestCase):
    """The PostToolUse hook decided failure from the output text; a nested
    `bun test` that printed "✗ FAIL" inside a wrapper exiting 0 was recorded as
    a command failure even though the details line said "code 0"."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location(
            "tokensafe_post_tool_use_hook", os.path.join(repo, "hooks", "post_tool_use.py"))
        cls.hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.hook)

    def test_exit_code_zero_wins_over_fail_text(self):
        out = "✗ FAIL test_x\nCommand exited with code 0\n"
        self.assertFalse(self.hook._command_failed(0, out))

    def test_wrapper_exit_line_is_read_when_host_has_no_code(self):
        out = "✗ FAIL: 12 failed\nCommand exited with code 0\n"
        self.assertEqual(self.hook._exit_code_from_output(out), 0)
        self.assertFalse(self.hook._command_failed(None, out))

    def test_nonzero_wrapper_line_is_a_failure(self):
        out = "Traceback (most recent call last):\nValueError: boom\nCommand exited with code 1\n"
        self.assertEqual(self.hook._exit_code_from_output(out), 1)
        self.assertTrue(self.hook._command_failed(None, out))

    def test_last_code_wins_over_an_inner_one(self):
        out = "inner: exit code 1\nall done\nCommand exited with code 0\n"
        self.assertEqual(self.hook._exit_code_from_output(out), 0)
        self.assertFalse(self.hook._command_failed(None, out))

    def test_text_fallback_still_catches_a_real_traceback_without_any_code(self):
        out = "Traceback (most recent call last):\n  File \"x.py\", line 1\nRuntimeError: boom\n"
        self.assertIsNone(self.hook._exit_code_from_output(out))
        self.assertTrue(self.hook._command_failed(None, out))

    def test_text_fallback_ignores_a_bare_fail_marker(self):
        out = "✗ FAIL nested test output only\n"
        self.assertFalse(self.hook._command_failed(None, out))

    def test_host_exit_code_string_zero(self):
        self.assertFalse(self.hook._command_failed("0", "✗ FAIL: x"))
        self.assertTrue(self.hook._command_failed("2", "whatever"))


class TestRunnerFailureTest(unittest.TestCase):
    def test_test_runner_failures_are_not_dead_ends(self):
        from hooks.post_tool_use import _is_test_runner_command
        for cmd in ("pytest -q tests/test_x.py", "python3 -m unittest discover tests",
                    "npm test", "npm run test -- --watch=false", "go test ./...",
                    "cargo test --lib", "npx vitest run", "tokensafe tests"):
            self.assertTrue(_is_test_runner_command(cmd), cmd)
        for cmd in ("npm run build", "cp a b", "python3 scripts/release.py"):
            self.assertFalse(_is_test_runner_command(cmd), cmd)

    def test_long_commands_keep_their_distinguishing_tail(self):
        from hooks.post_tool_use import _failure_summary
        prefix = "npm run build --workspace packages/checkout-service --configuration "
        a = _failure_summary(prefix + "production-a", 1, "")
        b = _failure_summary(prefix + "production-b", 1, "")
        self.assertNotEqual(a, b)
        self.assertIn("production-a", a)
        self.assertIn("production-b", b)


if __name__ == "__main__":
    unittest.main()
