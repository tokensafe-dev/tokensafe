"""apply_edits verify resolution: direct runners, per-repo overrides, budget.

A package manager that cannot start (pnpm with a root-owned store retried
forever) turned every edit into a client-side timeout; an unset tier is not the
only way a project can be unverifiable.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from tokensafe.batch_editor import detect_verify_command, validate_verify_command
from tokensafe.mcp_server import _default_verify_timeout


class VerifyResolverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def _write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_a_local_vitest_binary_is_preferred_over_pnpm(self):
        self._write("package.json", json.dumps({"scripts": {"test": "vitest run"}}))
        self._write("pnpm-lock.yaml", "")
        runner = os.path.join(self.root, "node_modules", ".bin", "vitest")
        self._write(os.path.join("node_modules", ".bin", "vitest"), "#!/bin/sh\n")

        argv = detect_verify_command(self.root)
        self.assertEqual(argv, [runner, "run"])
        _, error, _ = validate_verify_command(" ".join(argv), base_dir=self.root)
        self.assertIsNone(error, "the project's own runner must not be blocked")

    def test_a_missing_package_manager_yields_no_command(self):
        self._write("package.json", json.dumps({"scripts": {"test": "echo ok"}}))
        self._write("pnpm-lock.yaml", "")
        with mock.patch("tokensafe.batch_editor.shutil.which", return_value=None):
            self.assertIsNone(detect_verify_command(self.root))

    def test_a_repo_override_wins(self):
        self._write("package.json", json.dumps({"scripts": {"test": "vitest run"}}))
        self._write(".tokensafe/verify.json", json.dumps({"command": ["python3", "-m", "pytest", "-q"]}))
        self.assertEqual(
            detect_verify_command(self.root),
            ["python3", "-m", "pytest", "-q"],
        )

    def test_a_js_subproject_edit_does_not_run_the_python_suite(self):
        # 2026-12-16: a workspace root holding a Python repo next to a vite app
        # ran the root pytest for a .tsx edit and reported its fixture collection
        # error (docs/eval-fixtures/shop-bug) as a failed verify of a good edit.
        self._write("conftest.py", "")
        self._write("site/package.json", json.dumps({"scripts": {"build": "vite build"}}))
        self._write("site/src/App.tsx", "export const A = 1\n")
        self.assertIsNone(detect_verify_command(self.root, files=["site/src/App.tsx"]))
        # A Python edit in the root project still resolves a runner.
        self._write("pkg/mod.py", "x = 1\n")
        self._write("tests/test_mod.py", "import unittest\n")
        py_argv = detect_verify_command(self.root, files=["pkg/mod.py"])
        self.assertIsNotNone(py_argv)

    def test_the_inline_budget_stays_below_the_client_deadline(self):
        with mock.patch.dict(os.environ, {"TOKENSAFE_TOOL_TIMEOUT": "30"}, clear=False):
            os.environ.pop("TOKENSAFE_VERIFY_TIMEOUT", None)
            self.assertLessEqual(_default_verify_timeout(), 25)
        with mock.patch.dict(
            os.environ,
            {"TOKENSAFE_TOOL_TIMEOUT": "120", "TOKENSAFE_VERIFY_TIMEOUT": "120"},
            clear=False,
        ):
            self.assertLessEqual(_default_verify_timeout(), 115)


if __name__ == "__main__":
    unittest.main()
