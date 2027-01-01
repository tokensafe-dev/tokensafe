try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import json
import os
import subprocess
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class GuardExplainTest(unittest.TestCase):
    def _run(self, command):
        return subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "guard", "explain", command, "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_blocked_command_exits_two_with_reason(self):
        proc = self._run("rm -rf /")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["check"], "DESTRUCTIVE_RM")
        self.assertTrue(payload["reason"])

    def test_safe_command_exits_zero(self):
        proc = self._run("ls -la")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["status"], "allowed")
        self.assertIsNone(payload["check"])

    def test_secret_file_read_is_explained(self):
        proc = self._run("cat .env")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["status"], "blocked")
        self.assertIn("SECRET_FILE_READ", payload["check"])


if __name__ == "__main__":
    unittest.main()
