"""``proc_run.run_cancellable``: bounded timeout and bounded output drain.

The drain case is the one that used to hang an agent: a command exits while a
child it spawned keeps the inherited stdout/stderr open, so a pipe never reports
EOF and the caller blocks until the host gives up on the whole tool call.
"""

import os
import sys
import time
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.proc_run import run_cancellable


@unittest.skipUnless(os.name == "posix", "process-group semantics under test are POSIX")
class TestRunCancellable(unittest.TestCase):
    def test_captures_stdout_stderr_and_returncode(self):
        result = run_cancellable(["sh", "-c", "echo hi; echo oops >&2; exit 3"])
        self.assertEqual(result.status, "exited")
        self.assertEqual(result.returncode, 3)
        self.assertIn("hi", result.stdout)
        self.assertIn("oops", result.stderr)
        self.assertFalse(result.orphaned)

    def test_shell_string_runs_through_the_shell(self):
        result = run_cancellable("echo shell-ok", shell=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("shell-ok", result.stdout)

    def test_stderr_merged_into_stdout(self):
        import subprocess

        result = run_cancellable(["sh", "-c", "echo both >&2"], stderr=subprocess.STDOUT)
        self.assertIn("both", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_timeout_stops_the_group_and_keeps_partial_output(self):
        started = time.monotonic()
        result = run_cancellable(
            ["sh", "-c", "echo partial; sleep 30"], timeout=1.0, grace=0.2
        )
        elapsed = time.monotonic() - started
        self.assertEqual(result.status, "timeout")
        self.assertIsNone(result.returncode)
        self.assertIn("partial", result.stdout)
        self.assertLess(elapsed, 5.0)

    def test_background_child_does_not_block_the_drain(self):
        started = time.monotonic()
        result = run_cancellable(["sh", "-c", "echo ready; (sleep 2) &"])
        elapsed = time.monotonic() - started
        self.assertEqual(result.status, "exited")
        self.assertEqual(result.returncode, 0)
        self.assertIn("ready", result.stdout)
        self.assertTrue(result.orphaned, "a live group member must be reported")
        self.assertLess(elapsed, 1.5, "the call must not wait for the background child")

    def test_missing_executable_raises(self):
        with self.assertRaises(FileNotFoundError):
            run_cancellable(["/nonexistent/tokensafe-proc-run-test"])

    def test_binary_mode_returns_bytes(self):
        result = run_cancellable(["sh", "-c", "printf ab"], text=False)
        self.assertEqual(result.stdout, b"ab")


if __name__ == "__main__":
    unittest.main()
