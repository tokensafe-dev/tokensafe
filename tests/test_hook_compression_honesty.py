"""The PostToolUse compression path must not invent a status.

Two lies were load-bearing here: a `success: true` flag counted as exit 0, and
output that merely *looked* like a test summary was compacted behind a `PASS:`
header. Both made `cat run.log` read like a green test run.
"""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import hooks.claude_code_hook as cc_hook
from tokensafe.command_sanitizer import CommandSanitizer


def _verbose_pass(n=40):
    return "\n".join(f"ok line {i}" for i in range(n)) + "\n==== 40 passed in 0.10s ===="


class TestIsTestCommand(unittest.TestCase):
    def test_recognises_runners(self):
        cases = [
            ("pytest -q", "pytest"),
            ("cd api && python3 -m pytest tests/test_x.py", "pytest"),
            ("npm test", "package-manager-test"),
            ("pnpm -w test", "package-manager-test"),
            ("npx vitest run", "vitest"),
            ("jest --ci", "jest"),
            ("go test ./...", "go-test"),
            ("cargo test", "cargo-test"),
            ("bun test", "bun-test"),
            ("python3 -m unittest discover", "unittest"),
            ("tokensafe tests", "tokensafe-tests"),
        ]
        for cmd, name in cases:
            self.assertEqual(CommandSanitizer.is_test_command(cmd), name, cmd)

    def test_reading_a_log_is_not_running_a_suite(self):
        for cmd in ("cat run.log", 'grep "Tests: 5 passed" out.txt', "tail -n 50 test.out", "ls -la"):
            self.assertIsNone(CommandSanitizer.is_test_command(cmd), cmd)


class TestCompactGate(unittest.TestCase):
    def test_non_test_command_is_not_compacted(self):
        raw = _verbose_pass()
        self.assertIsNone(
            CommandSanitizer.compact_tool_output(
                "Bash", {"stdout": raw, "exit_code": 0}, "cat run.log"
            )
        )

    def test_test_command_is_compacted(self):
        res = CommandSanitizer.compact_tool_output(
            "Bash", {"stdout": _verbose_pass(), "exit_code": 0}, "pytest -q"
        )
        self.assertIsNotNone(res)
        self.assertIn("PASS: 40 passed in 0.10s", res[0])


class TestNoInventedStatus(unittest.TestCase):
    def test_success_flag_is_not_an_exit_code(self):
        self.assertIsNone(CommandSanitizer._extract_tool_stdout({"stdout": "x", "success": True})[1])
        self.assertIsNone(CommandSanitizer._extract_tool_stdout({"stdout": "x", "error": "boom"})[1])
        self.assertEqual(
            CommandSanitizer._extract_tool_stdout({"stdout": "x", "exit_code": 0})[1], 0
        )

    def test_unknown_status_never_yields_a_pass_header(self):
        res = CommandSanitizer.compact_tool_output(
            "Bash", {"stdout": _verbose_pass()}, "pytest -q"
        )
        self.assertIsNone(res)

    def test_unknown_status_failure_strip_admits_the_status(self):
        raw = (
            "Traceback (most recent call last):\n"
            '  File "x.py", line 1\n'
            + "\n".join(f"tests/test_x.py::test_{i} PASSED" for i in range(120))
        )
        res = CommandSanitizer.compact_tool_output("Bash", {"stdout": raw}, "pytest -q")
        self.assertIsNotNone(res)
        self.assertIn("[exit status not reported]", res[0])
        self.assertNotIn("PASS:", res[0])


class TestHookContract(unittest.TestCase):
    def _payload(self, command):
        return {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "tool_response": {"stdout": _verbose_pass(), "exit_code": 0},
            "session_id": "honesty_test",
        }

    def test_posttooluse_returns_additional_context_not_block(self):
        out = cc_hook.handle("PostToolUse", self._payload("pytest -q"))
        self.assertNotIn("decision", out)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[TokenSafe hook output", ctx)
        self.assertIn("PASS: 40 passed in 0.10s", ctx)

    def test_non_test_command_leaves_the_hook_empty(self):
        out = cc_hook.handle("PostToolUse", self._payload("cat run.log"))
        self.assertEqual(out, {})


if __name__ == "__main__":
    unittest.main()
