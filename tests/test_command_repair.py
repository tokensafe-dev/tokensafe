"""Tests for CommandSanitizer.repair and PreToolUse command repair hooks."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from hooks import pre_tool_use as agy_hook  # noqa: E402
from tokensafe.adapter_core import evaluate_cc_pre_tool_use  # noqa: E402
from tokensafe.command_sanitizer import CommandSanitizer  # noqa: E402


class CommandRepairTableTest(unittest.TestCase):
    def test_six_session_commands_repaired_deterministically(self):
        cases = [
            (
                "timeout 10 python3 -m unittest tests.test_panel",
                "darwin",
                None,
                lambda fixed: "timeout" not in fixed.split()[0] and "python3 -m unittest tests.test_panel" in fixed,
            ),
            (
                "timeout 10 pytest -q",
                "darwin",
                "/opt/homebrew/bin/gtimeout",
                lambda fixed: fixed.startswith("gtimeout 10 pytest -q"),
            ),
            (
                'pkill -f "panel --port 7799(("',
                "darwin",
                None,
                lambda fixed: "lsof -ti tcp:7799" in fixed and "xargs -r" not in fixed and "kill $pids" in fixed,
            ),
            (
                'pkill -f "python(foo|bar"',
                "darwin",
                None,
                lambda fixed: r"\(" in fixed and r"\|" in fixed,
            ),
            (
                "python3 -m unittest discover tests | tail -20",
                "darwin",
                None,
                lambda fixed: fixed.startswith("set -o pipefail;") and 'echo "__rc=$?"' in fixed,
            ),
            (
                "python3 -m unittest discover tests",
                "darwin",
                None,
                lambda fixed: fixed == "tokensafe tests",
            ),
        ]
        for cmd, plat, gtimeout_path, check in cases:
            with self.subTest(cmd=cmd, gtimeout=gtimeout_path):
                def _which(name, _gt=gtimeout_path):
                    if name == "timeout":
                        return None
                    if name == "gtimeout":
                        return _gt
                    return shutil.which(name)

                with patch("tokensafe.command_sanitizer.shutil.which", side_effect=_which):
                    fixed, reason = CommandSanitizer.repair(cmd, cwd=PROJECT_ROOT, platform=plat)
                self.assertIsNotNone(fixed, reason)
                self.assertTrue(reason)
                self.assertTrue(check(fixed), f"unexpected fix for {cmd!r}: {fixed!r}")

    def test_valid_pkill_patterns_are_left_alone(self):
        # A pattern that compiles is a deliberate regex; escaping it would change
        # what pkill matches. The session's `pkill -f "tokensafe.cli panel --port 7799"`
        # worked and was being denied once per restart.
        for pattern in ("tokensafe.cli panel --port 7799", "python(foo|bar)+.py"):
            with self.subTest(pattern=pattern):
                fixed, reason = CommandSanitizer.repair(f'pkill -f "{pattern}"', platform="darwin")
                self.assertIsNone(fixed)
                self.assertEqual(reason, "")

    def test_timeout_repair_preserves_shell_semantics(self):
        def _which(name):
            return None if name in ("timeout", "gtimeout") else shutil.which(name)

        cases = {
            "timeout 5 cat x 2>&1": "cat x 2>&1",
            "timeout 5 ls *.py": "ls *.py",
            'timeout 30 curl -s "$URL/api" -H "X-Tok: $TOK"': 'curl -s "$URL/api" -H "X-Tok: $TOK"',
            "FOO=1 timeout 5 python3 -c 'print(1)'": "FOO=1 python3 -c 'print(1)'",
        }
        with patch("tokensafe.command_sanitizer.shutil.which", side_effect=_which):
            for cmd, expected in cases.items():
                with self.subTest(cmd=cmd):
                    fixed, _reason = CommandSanitizer.repair(cmd, platform="darwin")
                    self.assertEqual(fixed, expected)

    def test_kill_switch_disables_repair(self):
        with patch.dict(os.environ, {"TOKENSAFE_COMMAND_REPAIR": "0"}):
            fixed, reason = CommandSanitizer.repair('pkill -f "a(b"', platform="darwin")
        self.assertIsNone(fixed)
        self.assertEqual(reason, "")


class CommandRepairHookIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_cmd_repair_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": os.path.join(self.tmp, "data"),
                "TOKENSAFE_HOME": os.path.join(self.tmp, "home"),
                "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "data", "metrics.db"),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    @patch.dict(os.environ, {"TOKENSAFE_COMMAND_REPAIR_AUTO": "0"})
    def test_zcode_pre_tool_use_denies_classes_1_to_3_and_allows_class_4(self):
        with patch("tokensafe.command_sanitizer.shutil.which", return_value=None), \
                patch("tokensafe.command_sanitizer.sys.platform", "darwin"):
            res1 = evaluate_cc_pre_tool_use(
                {"tool_name": "Bash", "tool_input": {"command": "timeout 5 echo ok"}, "cwd": self.tmp},
                agent="zcode",
            )
            self.assertEqual(res1["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("Retry with:", res1["hookSpecificOutput"]["permissionDecisionReason"])

        res2 = evaluate_cc_pre_tool_use(
            {"tool_name": "Bash", "tool_input": {"command": 'pkill -f "foo(bar"'}, "cwd": self.tmp},
            agent="zcode",
        )
        self.assertEqual(res2["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("Retry with:", res2["hookSpecificOutput"]["permissionDecisionReason"])

        res3 = evaluate_cc_pre_tool_use(
            {"tool_name": "Bash", "tool_input": {"command": "pytest tests/ | tail -5"}, "cwd": self.tmp},
            agent="zcode",
        )
        self.assertEqual(res3["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("set -o pipefail", res3["hookSpecificOutput"]["permissionDecisionReason"])

        # Class 4 runs as-is on ZCode/CC
        res4 = evaluate_cc_pre_tool_use(
            {"tool_name": "Bash", "tool_input": {"command": "python3 -m unittest discover tests"}, "cwd": self.tmp},
            agent="zcode",
        )
        self.assertEqual(res4, {})

    def test_zcode_pre_tool_use_substitutes_the_repaired_command(self):
        # Classes 1-3 are deterministic rewrites: substituting the input costs
        # no round trip, which the old deny-and-retry did on every piped build.
        res = evaluate_cc_pre_tool_use(
            {"tool_name": "Bash", "tool_input": {"command": "pytest tests/ | tail -5"}, "cwd": self.tmp},
            agent="zcode",
        )
        out = res["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "allow")
        self.assertIn("set -o pipefail", out["updatedInput"]["command"])
        self.assertIn("pytest tests/", out["updatedInput"]["command"])
        self.assertNotIn("Retry with:", out["permissionDecisionReason"])
        # The reason surfaces the rewrite details (old → new) for the transcript.
        self.assertIn("→", out["permissionDecisionReason"])
        self.assertIn("pytest tests/", out["permissionDecisionReason"])
        self.assertIn("pipefail", out["permissionDecisionReason"])

    def test_antigravity_hook_overwrites_even_with_zero_saved_tokens(self):
        payload = {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": 'pkill -f "foo(bar"'},
            },
            "cwd": self.tmp,
            "conversationId": "conv_repair_test",
        }
        res = agy_hook._handle(payload)
        self.assertEqual(res.get("decision"), "allow")
        self.assertIn("overwrite", res)
        self.assertIn(r"foo\(bar", res["overwrite"]["CommandLine"])

    def test_kill_switch_bypasses_hook_repair(self):
        with patch.dict(os.environ, {"TOKENSAFE_COMMAND_REPAIR": "0"}):
            res = evaluate_cc_pre_tool_use(
                {"tool_name": "Bash", "tool_input": {"command": "pytest tests/ | tail -5"}, "cwd": self.tmp},
                agent="zcode",
            )
        self.assertEqual(res, {})


if __name__ == "__main__":
    unittest.main()
