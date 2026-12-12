"""The project-declared command resolver (``tokensafe.project_commands``).

The contract these tests pin: TokenSafe never picks a runner the project did
not declare. Policy wins, the declared entry point is preserved (the package
manager runs the script, not a bare runner binary), and "nothing declared" is
an honest skip with the policy key named.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from tokensafe.batch_editor import detect_verify_command, resolve_auto_verify, validate_verify_command
from tokensafe.project_commands import resolve


class _Workspace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ts_project_commands_")
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name

    def _write(self, rel, text, mode=None):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path) or self.ws, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        if mode is not None:
            os.chmod(path, mode)
        return path

    def _json(self, rel, data):
        return self._write(rel, json.dumps(data))


class TestPolicyWins(_Workspace):
    def test_commands_test_in_policy_wins(self):
        self._json(".tokensafe/oumv.json", {"commands": {"test": ["python3", "-m", "pytest", "-q"]}})
        self._json("package.json", {"scripts": {"test": "vitest run"}})
        resolved = resolve(self.ws, "test")
        self.assertEqual(resolved.argv, ["python3", "-m", "pytest", "-q"])
        self.assertEqual(resolved.source, "policy")

    def test_string_form_is_shlexed(self):
        self._json(".tokensafe/oumv.json", {"commands": {"build": "make build"}})
        self.assertEqual(resolve(self.ws, "build").argv, ["make", "build"])

    def test_legacy_build_command_is_still_read(self):
        self._json(".tokensafe/oumv.json", {"build": {"command": ["make", "release"]}})
        self.assertEqual(resolve(self.ws, "build").argv, ["make", "release"])

    def test_authoritative_policy_overrides_the_repo_copy(self):
        from tokensafe import oumv_home

        home = os.path.join(self.ws, ".home")
        with mock.patch.dict(os.environ, {"TOKENSAFE_HOME": home}):
            policy_path = oumv_home.policy_file(self.ws)
            os.makedirs(os.path.dirname(policy_path), exist_ok=True)
            with open(policy_path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"commands": {"test": ["echo", "authoritative"]}}))
            self._json(".tokensafe/oumv.json", {"commands": {"test": ["echo", "repo"]}, "permissions": {"mutate": True}})
            merged = oumv_home.read_policy(self.ws)
        self.assertEqual(merged["commands"]["test"], ["echo", "authoritative"])
        self.assertTrue(merged["permissions"]["mutate"], "nested tables must merge, not replace")

    def test_nothing_declared_is_an_honest_skip(self):
        resolved = resolve(self.ws, "test")
        self.assertIsNone(resolved.argv)
        self.assertEqual(resolved.source, "none")
        self.assertIn("no declared test command", resolved.note)
        self.assertIn("commands.test", resolved.note)


class TestDeclaredEntryPoints(_Workspace):
    def test_the_declared_script_runs_through_the_package_manager(self):
        # The flags and env of the declared script must survive: a bare
        # `jest`/`vitest` would drop --config and NODE_ENV.
        self._json("package.json", {"scripts": {"test": "NODE_ENV=test jest --config config/jest.ci.js"}})
        self._write("package-lock.json", "{}")
        resolved = resolve(self.ws, "test")
        self.assertEqual(resolved.argv, ["npm", "test", "--silent"])
        self.assertEqual(resolved.source, "project")

    def test_a_literal_runner_script_may_use_the_local_binary(self):
        self._json("package.json", {"scripts": {"test": "vitest run"}})
        self._write("pnpm-lock.yaml", "")
        runner = self._write(os.path.join("node_modules", ".bin", "vitest"), "#!/bin/sh\n", mode=0o755)
        with mock.patch("tokensafe.project_commands.shutil.which", return_value="/usr/bin/pnpm"):
            resolved = resolve(self.ws, "test")
        self.assertEqual(resolved.argv, [runner, "run"])

    def test_makefile_target_is_the_projects_command(self):
        self._write("Makefile", "test:\n\t@true\n")
        with mock.patch("tokensafe.project_commands.shutil.which", return_value="/usr/bin/make"):
            self.assertEqual(resolve(self.ws, "test").argv, ["make", "test"])

    def test_tox_owns_the_python_suite(self):
        self._write("tox.ini", "[testenv]\ncommands = pytest\n")
        with mock.patch("tokensafe.project_commands.shutil.which", return_value="/usr/local/bin/tox"):
            self.assertEqual(resolve(self.ws, "test").argv, ["tox"])

    def test_project_venv_interpreter_is_preferred(self):
        self._write("pyproject.toml", "[project]\nname = 'demo'\n")
        venv = self._write(os.path.join(".venv", "bin", "python"), "#!/bin/sh\n", mode=0o755)
        resolved = resolve(self.ws, "test")
        self.assertEqual(resolved.argv, [venv, "-m", "pytest", "-q"])
        argv, error, _ = validate_verify_command(" ".join(resolved.argv), self.ws)
        self.assertIsNotNone(argv, error)

    def test_a_unittest_project_uses_unittest_not_a_missing_pytest(self):
        self._write("tests/test_demo.py", "import unittest\n\nclass T(unittest.TestCase):\n    pass\n")
        with mock.patch("tokensafe.project_commands._python_interpreter", return_value="python3"), \
             mock.patch("tokensafe.project_commands._python_module_available", return_value=False):
            resolved = resolve(self.ws, "test")
        self.assertEqual(resolved.argv, ["python3", "-m", "unittest", "discover", "-q", "-s", "tests", "-t", "."])
        self.assertEqual(resolved.source, "project")
        self.assertIn("unittest", resolved.note)

    def test_a_declared_but_missing_pytest_is_an_honest_skip(self):
        self._write("pytest.ini", "[pytest]\n")
        self._write("tests/test_demo.py", "def test_demo():\n    assert True\n")
        with mock.patch("tokensafe.project_commands._python_interpreter", return_value="python3"), \
             mock.patch("tokensafe.project_commands._python_module_available", return_value=False):
            resolved = resolve(self.ws, "test")
        self.assertIsNone(resolved.argv)
        self.assertIn("pytest is declared but not installed", resolved.note)

    def test_a_declared_and_available_pytest_still_wins(self):
        self._write("pytest.ini", "[pytest]\n")
        self._write("tests/test_demo.py", "def test_demo():\n    assert True\n")
        with mock.patch("tokensafe.project_commands._python_interpreter", return_value="python3"), \
             mock.patch("tokensafe.project_commands._python_module_available", return_value=True):
            resolved = resolve(self.ws, "test")
        self.assertEqual(resolved.argv, ["python3", "-m", "pytest", "-q"])

    def test_unittest_stays_even_when_pytest_is_installed_but_not_declared(self):
        self._write("tests/test_demo.py", "import unittest\n")
        with mock.patch("tokensafe.project_commands._python_interpreter", return_value="python3"), \
             mock.patch("tokensafe.project_commands._python_module_available", return_value=True):
            resolved = resolve(self.ws, "test")
        self.assertEqual(resolved.argv, ["python3", "-m", "unittest", "discover", "-q", "-s", "tests", "-t", "."])

    def test_composer_script(self):
        self._json("composer.json", {"scripts": {"test": "phpunit"}})
        with mock.patch("tokensafe.project_commands.shutil.which", return_value="/usr/local/bin/composer"):
            resolved = resolve(self.ws, "test")
        self.assertEqual(resolved.argv, ["composer", "run-script", "test"])
        argv, error, _ = validate_verify_command(" ".join(resolved.argv), self.ws)
        self.assertIsNotNone(argv, error)

    def test_maven_wrapper(self):
        self._write("pom.xml", "<project/>")
        wrapper = self._write("mvnw", "#!/bin/sh\n", mode=0o755)
        resolved = resolve(self.ws, "test")
        self.assertEqual(resolved.argv, [wrapper, "-q", "test"])
        argv, error, _ = validate_verify_command(" ".join(resolved.argv), self.ws)
        self.assertIsNotNone(argv, error)

    def test_go_module(self):
        self._write("go.mod", "module example.com/demo\n")
        with mock.patch("tokensafe.project_commands.shutil.which", return_value="/usr/local/bin/go"):
            self.assertEqual(resolve(self.ws, "test", files=["svc/handler.go"]).argv, ["go", "test", "./svc"])
            self.assertEqual(resolve(self.ws, "build").argv, ["go", "build", "./..."])


class TestWorkspaceScripts(_Workspace):
    def test_a_declared_project_script_is_executable(self):
        self._write("check.sh", "#!/bin/sh\nexit 0\n", mode=0o755)
        argv, error, _ = validate_verify_command("./check.sh", self.ws)
        self.assertIsNotNone(argv, error)

    def test_a_symlink_escaping_the_workspace_is_blocked(self):
        outside = tempfile.TemporaryDirectory(prefix="ts_outside_")
        self.addCleanup(outside.cleanup)
        target = os.path.join(outside.name, "evil.sh")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexit 0\n")
        os.chmod(target, 0o755)
        os.symlink(target, os.path.join(self.ws, "link.sh"))
        argv, error, check = validate_verify_command("./link.sh", self.ws)
        self.assertIsNone(argv)
        self.assertEqual(check, "VERIFY_COMMAND_BLOCKED")
        self.assertIn("Path-qualified", error)

    def test_node_modules_is_not_a_project_script_tree(self):
        self._write(os.path.join("node_modules", "tool", "evil.sh"), "#!/bin/sh\nexit 0\n", mode=0o755)
        argv, _error, check = validate_verify_command("./node_modules/tool/evil.sh", self.ws)
        self.assertIsNone(argv)
        self.assertEqual(check, "VERIFY_COMMAND_BLOCKED")


class TestAutoVerifyUsesTheResolver(_Workspace):
    def test_policy_command_is_used_by_apply_edits_auto(self):
        self._write("target.py", "value = 1\n")
        self._json(".tokensafe/oumv.json", {"commands": {"test": "python3 -m unittest -q"}})
        argv, note, source = resolve_auto_verify(self.ws, files=["target.py"], with_source=True)
        self.assertEqual(argv, ["python3", "-m", "unittest", "-q"])
        self.assertEqual(source, "policy", note)

    def test_nothing_declared_returns_the_policy_hint(self):
        self._write("plain.py", "value = 1\n")
        argv, note = resolve_auto_verify(self.ws, files=["plain.py"])
        self.assertIsNone(argv)
        self.assertIn("no declared test command", note)
        self.assertIsNone(detect_verify_command(self.ws))


class TestBooleanVerifyAlias(_Workspace):
    def setUp(self):
        super().setUp()
        if not shutil.which("make"):
            self.skipTest("make is not available")
        self._write("target.py", "value = 1\n")
        self._write("Makefile", "test:\n\t@true\n")
        self.edits = [{"path": "target.py", "hunks": [{"target": "value = 1", "replacement": ["value = 2"]}]}]

    def _dispatch(self, **extra):
        from tokensafe import mcp_server

        with mock.patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "off"}):
            return mcp_server._dispatch_tool_call(
                "apply_edits", {"root": self.ws, "edits": self.edits, **extra}
            )

    def test_true_runs_the_project_command(self):
        res = self._dispatch(verify=True)
        text = res["content"][0]["text"]
        self.assertIn("Inline Verify", text)
        self.assertIn("PASS", text)
        self.assertIn("project-declared", text)

    def test_false_skips_the_verify(self):
        res = self._dispatch(verify=False)
        self.assertNotIn("Inline Verify", res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
