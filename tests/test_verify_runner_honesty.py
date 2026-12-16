"""apply_edits verify: the edit's outcome and the verdict are reported separately.

1. verify="auto" picked `python3 -m pytest` for every Python project; without
   pytest installed the run printed "No module named pytest" and a good edit was
   reported as "Batch edits failed (0 error(s))".
2. A docs-only edit ran the whole suite.
3. The verify flag ban was global, so `pytest -c pytest.ini`, `tsc -p tsconfig.json`,
   `dotnet test -c Release` and `tox -e py311` were refused as if they were
   `python -c` / `node -e`.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe.batch_editor import (
    _verify_runner_missing,
    execute_batch_edits,
    resolve_auto_verify,
    validate_verify_command,
)

UNITTEST_CASE = (
    "import unittest\n\n\nclass T(unittest.TestCase):\n"
    "    def test_ok(self):\n        self.assertTrue(True)\n"
)
FAILING_CASE = (
    "import unittest\n\n\nclass T(unittest.TestCase):\n"
    "    def test_fails(self):\n        self.fail('boom')\n"
)


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class _Workspace(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_verify_honest_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        _write(os.path.join(self.ws, "pyproject.toml"), "[project]\nname = 'demo'\n")
        _write(os.path.join(self.ws, "pkg", "__init__.py"), "")
        _write(os.path.join(self.ws, "pkg", "mod.py"), "X = 1\n")

    def _edit(self):
        return [{"path": "pkg/mod.py", "hunks": [{"target": "X = 1", "replacement": ["X = 2"]}]}]


class TestAutoVerifyRunnerChoice(_Workspace):
    def test_unittest_suite_runs_with_unittest_when_pytest_is_absent(self):
        _write(os.path.join(self.ws, "tests", "test_mod.py"), UNITTEST_CASE)
        with patch("tokensafe.project_commands._python_module_available", return_value=False):
            argv, note = resolve_auto_verify(self.ws, files=["pkg/mod.py"])
        self.assertEqual(argv, ["python3", "-m", "unittest", "-q", "tests/test_mod.py"])
        self.assertIn("unittest", note)

    def test_whole_suite_fallback_discovers_the_test_dir(self):
        _write(os.path.join(self.ws, "tests", "__init__.py"), "")
        _write(os.path.join(self.ws, "tests", "test_mod.py"), UNITTEST_CASE)
        with patch("tokensafe.project_commands._python_module_available", return_value=False):
            argv, _note = resolve_auto_verify(self.ws, files=["conftest.py"])
        self.assertEqual(argv, ["python3", "-m", "unittest", "discover", "-q", "-s", "tests", "-t", "."])

    def test_pytest_style_tests_are_skipped_not_handed_to_unittest(self):
        _write(os.path.join(self.ws, "tests", "test_mod.py"), "def test_ok():\n    assert True\n")
        with patch("tokensafe.project_commands._python_module_available", return_value=False):
            argv, note = resolve_auto_verify(self.ws, files=["pkg/mod.py"])
        self.assertIsNone(argv)
        self.assertIn("pytest", note)

    def test_unmapped_source_skips_the_whole_suite_in_a_unittest_project(self):
        _write(os.path.join(self.ws, "tests", "test_other.py"), UNITTEST_CASE)
        with patch("tokensafe.project_commands._python_module_available", return_value=False):
            argv, note = resolve_auto_verify(self.ws, files=["pkg/orphan.py"])
        self.assertIsNone(argv)
        self.assertIn("no test file maps", note)
        self.assertIn("pkg/orphan.py", note)

    def test_policy_command_still_decides_when_nothing_maps(self):
        _write(os.path.join(self.ws, "tests", "test_other.py"), UNITTEST_CASE)
        _write(os.path.join(self.ws, ".tokensafe", "oumv.json"),
               '{"commands": {"test": "python3 -m unittest -q"}}')
        argv, _note, source = resolve_auto_verify(
            self.ws, files=["pkg/orphan.py"], with_source=True
        )
        self.assertEqual(argv, ["python3", "-m", "unittest", "-q"])
        self.assertEqual(source, "policy")

    def test_end_to_end_unmapped_edit_is_unverified_not_a_full_run(self):
        _write(os.path.join(self.ws, "tests", "test_other.py"), UNITTEST_CASE)
        with patch("tokensafe.project_commands._python_module_available", return_value=False):
            res = execute_batch_edits(edits=self._edit(), verify="auto", cwd=self.ws)
        self.assertTrue(res["success"], res.get("verify"))
        self.assertTrue(res["edits_applied"])
        self.assertIsNone(res["verify"]["passed"])
        self.assertIn("no test file maps", res["verify"]["note"])

    def test_pytest_is_kept_when_installed(self):
        _write(os.path.join(self.ws, "tests", "test_mod.py"), UNITTEST_CASE)
        # A declared pytest outranks the unittest import in the tests.
        _write(os.path.join(self.ws, "pytest.ini"), "[pytest]\n")
        with patch("tokensafe.project_commands._python_module_available", return_value=True), \
                patch("tokensafe.batch_editor._python_module_available", return_value=True):
            argv, _note = resolve_auto_verify(self.ws, files=["pkg/mod.py"])
        self.assertEqual(argv, ["python3", "-m", "pytest", "-q", "tests/test_mod.py"])

    def test_docs_only_edit_skips_auto_verify(self):
        _write(os.path.join(self.ws, "tests", "test_mod.py"), UNITTEST_CASE)
        argv, note = resolve_auto_verify(self.ws, files=["README.md", "docs/logo.png"])
        self.assertIsNone(argv)
        self.assertIn("documentation", note)

    def test_end_to_end_unittest_project_passes(self):
        _write(os.path.join(self.ws, "tests", "test_mod.py"), UNITTEST_CASE)
        with patch("tokensafe.project_commands._python_module_available", return_value=False):
            res = execute_batch_edits(edits=self._edit(), verify="auto", cwd=self.ws)
        self.assertTrue(res["success"], res.get("verify"))
        self.assertTrue(res["verify"]["passed"])
        self.assertTrue(res["edits_applied"])

    def test_inherited_engine_pythonpath_does_not_shadow_the_project(self):
        # The npm launcher exports PYTHONPATH=<engine root>. The verify subprocess
        # inherited it and imported the ENGINE's `tests` package, so a good edit was
        # reported as a failed verify (`No module named 'tests.test_mod'`).
        _write(os.path.join(self.ws, "tests", "test_mod.py"), UNITTEST_CASE)
        engine_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with patch("tokensafe.project_commands._python_module_available", return_value=False), \
                patch.dict(os.environ, {"PYTHONPATH": engine_root}):
            res = execute_batch_edits(edits=self._edit(), verify="auto", cwd=self.ws)
        self.assertTrue(res["success"], res.get("verify"))
        self.assertTrue(res["verify"]["passed"])


class TestMissingRunnerIsUnverified(_Workspace):
    def test_no_module_named_runner(self):
        self.assertIn(
            "'pytest' is not installed",
            _verify_runner_missing(["python3", "-m", "pytest", "-q"], 1,
                                   "/usr/bin/python3: No module named pytest\n"),
        )
        self.assertEqual(_verify_runner_missing(["python3", "-m", "pytest"], 1, "FAILED tests/test_x.py"), "")
        self.assertIn("command not found", _verify_runner_missing(["npm", "test"], 127, "sh: vitest: command not found"))

    def test_execute_reports_missing_module_as_unverified(self):
        from tokensafe.proc_run import ProcResult
        missing = ProcResult("exited", 1, "/usr/bin/python3: No module named pytest\n", "", 0.01, 0)
        with patch("tokensafe.proc_run.run_cancellable", return_value=missing):
            res = execute_batch_edits(edits=self._edit(), verify="python3 -m pytest -q", cwd=self.ws)
        self.assertTrue(res["success"])
        self.assertIsNone(res["verify"]["passed"])
        self.assertTrue(res["verify"]["runner_missing"])
        self.assertTrue(res["edits_applied"])

    def test_execute_reports_binary_not_on_path_as_unverified(self):
        with patch("tokensafe.proc_run.run_cancellable", side_effect=FileNotFoundError("ctest")):
            res = execute_batch_edits(edits=self._edit(), verify="ctest", cwd=self.ws)
        self.assertTrue(res["success"])
        self.assertIsNone(res["verify"]["passed"])
        with open(os.path.join(self.ws, "pkg", "mod.py"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "X = 2\n")


class TestReportSeparatesEditFromVerdict(_Workspace):
    def _call(self, **extra):
        _write(os.path.join(self.ws, "test_failing.py"), FAILING_CASE)
        args = {"edits": self._edit(), "cwd": self.ws, "verify": "python3 -m unittest test_failing"}
        args.update(extra)
        res = mcp._dispatch_tool_call("apply_edits", args)
        return res["content"][0]["text"]

    def test_red_verify_with_kept_edits_says_applied(self):
        text = self._call()
        self.assertNotIn("Batch edits failed", text)
        self.assertIn("✔ Applied 1 file(s); ✖ inline verify failed — edits kept", text)
        with open(os.path.join(self.ws, "pkg", "mod.py"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "X = 2\n")

    def test_red_verify_with_strict_rollback_says_rolled_back(self):
        text = self._call(strict_verify=True)
        self.assertNotIn("Batch edits failed", text)
        self.assertIn("edits rolled back", text)

    def test_implicit_verify_is_labelled(self):
        _write(os.path.join(self.ws, "tests", "test_mod.py"), UNITTEST_CASE)
        with patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "auto"}), \
             patch("tokensafe.project_commands._python_module_available", return_value=False):
            res = mcp._dispatch_tool_call("apply_edits", {"edits": self._edit(), "cwd": self.ws})
        self.assertIn("verify ran by default", res["content"][0]["text"])


class TestVerifyFlagsArePerRunner(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_verify_flags_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def test_config_and_project_flags_are_accepted(self):
        for cmd in (
            "python3 -m pytest -c pytest.ini",
            "pytest -p no:cacheprovider",
            "pytest -k \"-c\"",
            "tsc -p tsconfig.json",
            "jest -c jest.config.js",
            "dotnet test -c Release",
            "cargo test -p mycrate",
            "cargo test --package mycrate",
            "tox -e py311",
            "eslint -c .eslintrc.json src",
        ):
            argv, err, _ = validate_verify_command(cmd, self.ws)
            self.assertIsNotNone(argv, f"{cmd!r} should be accepted: {err}")

    def test_code_execution_flags_stay_blocked(self):
        for cmd in (
            "python3 -c 'print(1)'",
            "npm test -e 'require(\"child_process\")'",
            "npm test --require ./evil.js",
            "pnpm test --import=./evil.mjs",
            "bun run test --preload ./evil.ts",
            "go test -exec ./evil ./...",
            "go test -toolexec=./evil ./...",
            "pytest --eval=1",
            "npm test --registry=https://evil.example",
        ):
            argv, err, check = validate_verify_command(cmd, self.ws)
            self.assertIsNone(argv, f"{cmd!r} should be blocked")
            self.assertEqual(check, "VERIFY_COMMAND_BLOCKED")


if __name__ == "__main__":
    unittest.main()
