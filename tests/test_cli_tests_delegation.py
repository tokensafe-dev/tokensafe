"""`tokensafe tests` must work in a user project, not only in the engine checkout.

The installed npm package has no `PROJECT_ROOT/tests`, so the old branch printed
"No tests/ directory found" — the paidz session hit it twice and had to fall back
to `tokensafe wrap`.
"""
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import tokensafe.cli as cli


class TestsDelegationTest(unittest.TestCase):
    def setUp(self):
        self.pkg_root = tempfile.mkdtemp(prefix="tokensafe_pkg_")
        self.addCleanup(shutil.rmtree, self.pkg_root, ignore_errors=True)
        self.calls = []
        self.runner = patch.object(
            cli, "_run_wrapped_command",
            side_effect=lambda cmd, **kwargs: self.calls.append(cmd) or 0,
        )
        self.runner.start()
        self.addCleanup(self.runner.stop)
        self.root_patch = patch.object(cli, "PROJECT_ROOT", self.pkg_root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def test_explicit_command_is_wrapped(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            with self.assertRaises(SystemExit) as cm:
                cli.main(["tests", "bun test src/module.test.ts"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(self.calls, ["bun test src/module.test.ts"])

    def test_no_command_detects_the_project_runner(self):
        with patch("tokensafe.batch_editor.detect_verify_command", return_value=["bun", "test"]), \
             patch("os.getcwd", return_value=self.pkg_root):
            out = io.StringIO()
            with patch("sys.stdout", out):
                with self.assertRaises(SystemExit) as cm:
                    cli.main(["tests"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(self.calls, ["bun test"])
        self.assertIn("Detected project test command", out.getvalue())

    def test_no_runner_is_an_honest_error(self):
        with patch("tokensafe.batch_editor.detect_verify_command", return_value=None), \
             patch("os.getcwd", return_value=self.pkg_root):
            out = io.StringIO()
            with patch("sys.stdout", out):
                with self.assertRaises(SystemExit) as cm:
                    cli.main(["tests"])
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(self.calls, [])
        self.assertIn("No project test runner detected", out.getvalue())

    def test_engine_checkout_path_is_unchanged(self):
        os.makedirs(os.path.join(self.pkg_root, "tests"), exist_ok=True)
        from types import SimpleNamespace

        fake = SimpleNamespace(
            returncode=0,
            stdout="ok",
            stderr="",
            status="exited",
            orphaned=False,
            pgid=None,
        )
        with patch("tokensafe.proc_run.run_cancellable", return_value=fake) as run:
            with patch("sys.stdout", io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    cli.main(["tests", "pytest"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(self.calls, [])
        self.assertTrue(run.called)
        self.assertIn("-m", run.call_args[0][0][:3])


if __name__ == "__main__":
    unittest.main()
