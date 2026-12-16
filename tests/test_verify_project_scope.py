"""Auto-verify scoping: the edited files' project, not the folder the session runs in.

In a workspace that is a folder of repos (or a monorepo) the workspace root can
belong to a different project than the edited file: an edit to
`site/scripts/harness.mjs` ran the root's `python3 -m pytest -q`, which collected
every repo's tests and failed on unrelated imports. Resolution must scope to the
edited files' own project and run the command there.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.batch_editor import detect_verify_command, execute_batch_edits, resolve_auto_verify
from tokensafe.project_commands import resolve


def _write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    if mode:
        os.chmod(path, mode)


class TestProjectScope(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_verify_scope_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def _folder_of_repos(self):
        # The workspace root has a stray empty `tests/` (only `__pycache__`),
        # the edit is in a JS project that declares no test script.
        os.makedirs(os.path.join(self.ws, "tests", "__pycache__"), exist_ok=True)
        _write(os.path.join(self.ws, "tests", "__pycache__", "x.cpython-313.pyc"), "")
        _write(os.path.join(self.ws, "site", "package.json"), json.dumps({"name": "site"}))
        _write(os.path.join(self.ws, "site", "scripts", "harness.mjs"), "const x = 1\n")

    def test_empty_tests_dir_is_not_a_python_declaration(self):
        os.makedirs(os.path.join(self.ws, "tests", "__pycache__"), exist_ok=True)
        with patch("tokensafe.project_commands._python_module_available", return_value=True):
            resolved = resolve(self.ws, "test")
        self.assertIsNone(resolved.argv)
        self.assertEqual(resolved.source, "none")

    def test_edit_in_nested_project_does_not_run_the_root_python_suite(self):
        self._folder_of_repos()
        with patch("tokensafe.project_commands._python_module_available", return_value=True):
            argv, note = resolve_auto_verify(self.ws, files=["site/scripts/harness.mjs"])
        self.assertIsNone(argv)
        self.assertIn("no declared test command", note)

    def test_nested_projects_own_command_wins(self):
        _write(os.path.join(self.ws, "pyproject.toml"), "[project]\nname = 'root'\n")
        _write(os.path.join(self.ws, "tests", "test_root.py"), "import unittest\n")
        _write(os.path.join(self.ws, "site", "package.json"),
               json.dumps({"scripts": {"test": "vitest run"}}))
        _write(os.path.join(self.ws, "site", "src", "a.ts"), "export const x = 1\n")
        with patch("tokensafe.project_commands._python_module_available", return_value=True), \
                patch("tokensafe.project_commands.shutil.which", return_value="/usr/bin/npm"):
            argv = detect_verify_command(self.ws, files=["site/src/a.ts"])
        self.assertEqual(argv, ["npm", "test", "--silent"])

    def test_monorepo_root_declaration_covers_a_nested_package_with_none(self):
        _write(os.path.join(self.ws, "package.json"), json.dumps({"scripts": {"test": "vitest run"}}))
        _write(os.path.join(self.ws, "packages", "app", "package.json"), json.dumps({"name": "app"}))
        _write(os.path.join(self.ws, "packages", "app", "src", "a.ts"), "export const x = 1\n")
        with patch("tokensafe.project_commands.shutil.which", return_value="/usr/bin/npm"):
            argv = detect_verify_command(self.ws, files=["packages/app/src/a.ts"])
        self.assertEqual(argv, ["npm", "test", "--silent"])

    def test_edits_spanning_two_projects_do_not_run_one_projects_suite(self):
        _write(os.path.join(self.ws, "site", "package.json"),
               json.dumps({"scripts": {"test": "node --test"}}))
        _write(os.path.join(self.ws, "site", "a.js"), "x\n")
        _write(os.path.join(self.ws, "api", "go.mod"), "module demo\n")
        _write(os.path.join(self.ws, "api", "b.go"), "package api\n")
        with patch("tokensafe.project_commands.shutil.which", return_value="/usr/bin/npm"):
            argv, note = resolve_auto_verify(self.ws, files=["site/a.js", "api/b.go"])
        self.assertIsNone(argv)
        self.assertIn("no declared test command", note)

    def test_workspace_policy_still_wins_over_the_nested_project(self):
        self._folder_of_repos()
        _write(os.path.join(self.ws, ".tokensafe", "oumv.json"),
               json.dumps({"commands": {"test": ["echo", "policy"]}}))
        argv, _note, source = resolve_auto_verify(
            self.ws, files=["site/scripts/harness.mjs"], with_source=True)
        self.assertEqual(argv, ["echo", "policy"])
        self.assertEqual(source, "policy")

    @unittest.skipUnless(shutil.which("npm") and shutil.which("node"), "npm/node not on PATH")
    def test_verify_runs_in_the_edited_files_project(self):
        _write(os.path.join(self.ws, "site", "package.json"),
               json.dumps({"name": "site", "scripts": {"test": "node check-cwd.js"}}))
        _write(os.path.join(self.ws, "site", "check-cwd.js"),
               "if (!require('fs').existsSync('package.json')) process.exit(1)\n")
        _write(os.path.join(self.ws, "site", "scripts", "harness.mjs"), "const x = 1\n")
        edits = [{
            "path": "site/scripts/harness.mjs",
            "hunks": [{"target": "const x = 1", "replacement": ["const x = 2"]}],
        }]
        res = execute_batch_edits(edits=edits, verify="auto", cwd=self.ws)
        self.assertTrue(res["success"], res.get("verify"))
        self.assertTrue(res["verify"]["passed"], res.get("verify"))
        self.assertEqual(res["verify"]["command"], "npm test --silent")


if __name__ == "__main__":
    unittest.main()
