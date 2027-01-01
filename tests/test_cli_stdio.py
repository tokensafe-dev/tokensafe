"""The CLI with a closed pipe, a deleted folder, captured output and empty state."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

try:
    from tests import _isolation  # noqa: F401
except ImportError:
    import _isolation  # type: ignore  # noqa: F401

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class CliStdioTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ts_cli_stdio_")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "FORCE_COLOR")}
        self.env.update({
            "HOME": self.home, "USERPROFILE": self.home, "TOKENSAFE_TEST_HOME": self.home,
            "TOKENSAFE_HOME": os.path.join(self.home, ".tokensafe"),
            "TOKENSAFE_DATA_DIR": os.path.join(self.home, ".tokensafe", "data"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1", "TOKENSAFE_NO_SELF_HEAL": "1",
            "https_proxy": "http://127.0.0.1:9", "PYTHONPATH": ROOT,
        })

    def _command(self, *args):
        return [sys.executable, os.path.join(ROOT, "bin", "tokensafe"), *args]

    def _run(self, *args, **env):
        return subprocess.run(self._command(*args), cwd=self.home, env={**self.env, **env},
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", timeout=60)

    @unittest.skipIf(os.name == "nt", "POSIX pipes")
    def test_a_closed_pipe_ends_quietly(self):
        for args in (("help",), ("status",)):
            proc = subprocess.Popen(self._command(*args), cwd=self.home, env=self.env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            proc.stdout.close()
            err = proc.stderr.read().decode("utf-8", "replace")
            proc.stderr.close()
            proc.wait(60)
            self.assertNotIn("BrokenPipe", err)

    @unittest.skipIf(os.name == "nt", "POSIX pipes")
    def test_a_closed_pipe_ends_quietly_when_the_write_itself_fails(self):
        script = ("from unittest import mock; from tokensafe import cli\n"
                  "with mock.patch.object(cli.command_registry, 'render_help', lambda _v: 'x' * 1_000_000):\n"
                  "    cli.main(['help'])\n")
        reader, writer = os.pipe()
        os.close(reader)
        try:
            result = subprocess.run([sys.executable, "-c", script], cwd=self.home, env=self.env, stdout=writer,
                                    stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=60)
        finally:
            os.close(writer)
        self.assertEqual((result.returncode, result.stderr), (141, ""))

    @unittest.skipIf(os.name == "nt", "Windows cannot delete a folder in use")
    def test_a_deleted_folder_is_named_instead_of_a_traceback(self):
        script = 'd=$(mktemp -d); cd "$d"; rmdir "$d"; exec "$@"'
        result = subprocess.run(["/bin/sh", "-c", script, "sh", *self._command("init")], env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no longer exists", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "AGENTS.md")))

    def test_captured_output_has_no_color_codes_unless_asked(self):
        self.assertNotIn("\x1b[", self._run("status").stdout)
        self.assertIn("\x1b[", self._run("status", FORCE_COLOR="1").stdout)
        self.assertNotIn("\x1b[", self._run("status", FORCE_COLOR="1", NO_COLOR="1").stdout)

    def test_budget_works_before_anything_was_measured(self):
        result = self._run("budget")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not measured yet", result.stdout)
        self.assertNotIn("None", result.stdout)


if __name__ == "__main__":
    unittest.main()
