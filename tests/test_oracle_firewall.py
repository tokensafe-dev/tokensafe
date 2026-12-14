"""Tests for tokensafe.oracle_firewall."""

import os
import tempfile
import unittest

from tokensafe.oracle_firewall import (
    FirewallPolicy,
    FirewallViolation,
    is_protected_review_path,
    prepare_isolated_workspace,
    wrap_tool_with_firewall,
)


class TestOracleFirewall(unittest.TestCase):
    def test_blocks_denied_and_outside_paths_including_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "repo")
            secret_dir = os.path.join(tmp, "study")
            os.makedirs(ws)
            os.makedirs(secret_dir)
            with open(os.path.join(ws, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")
            oracle_file = os.path.join(secret_dir, "tasks.json")
            with open(oracle_file, "w", encoding="utf-8") as fh:
                fh.write("{}\n")
            # Symlink inside workspace pointing to denied oracle file
            os.symlink(oracle_file, os.path.join(ws, "leak.json"))

            policy = FirewallPolicy(ws, denied_paths=[secret_dir], denied_globs=["tests/oracle_*.py"])
            self.assertTrue(os.path.realpath(policy.assert_readable("app.py")).endswith("app.py"))

            with self.assertRaises(FirewallViolation):
                policy.assert_readable("leak.json")
            with self.assertRaises(FirewallViolation):
                policy.assert_readable("../study/tasks.json")
            with self.assertRaises(FirewallViolation):
                policy.assert_readable("tests/oracle_hidden.py")
            with self.assertRaises(FirewallViolation):
                policy.assert_writable("tests/oracle_hidden.py")

    def test_wrap_tool_and_guard_mcp_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "repo")
            os.makedirs(ws)
            hidden = os.path.join(tmp, "hidden.json")
            with open(hidden, "w", encoding="utf-8") as fh:
                fh.write("secret")
            policy = FirewallPolicy(ws, denied_paths=[hidden])

            called = []

            def fake_read(path: str, **_kw):
                called.append(path)
                return "ok"

            wrapped = wrap_tool_with_firewall("smart_read_file", fake_read, policy)
            self.assertEqual(wrapped(path="src/a.py"), "ok")
            res = wrapped(path=hidden)
            self.assertTrue(str(res).startswith("firewall:"))
            self.assertEqual(called, ["src/a.py"])

            err = policy.guard_mcp_call("smart_bundle", {"targets": [{"path": hidden}]})
            self.assertIsNotNone(err)

    def test_prepare_isolated_workspace_strips_git_and_excluded_globs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            dst = os.path.join(tmp, "dst")
            os.makedirs(os.path.join(src, ".git"))
            os.makedirs(os.path.join(src, "tests"))
            with open(os.path.join(src, ".git", "HEAD"), "w", encoding="utf-8") as fh:
                fh.write("ref: refs/heads/main\n")
            with open(os.path.join(src, "main.py"), "w", encoding="utf-8") as fh:
                fh.write("print('ok')\n")
            with open(os.path.join(src, "tests", "oracle_test.py"), "w", encoding="utf-8") as fh:
                fh.write("assert True\n")

            prepare_isolated_workspace(src, dst, exclude_globs=["tests/oracle_*.py"])
            self.assertTrue(os.path.isfile(os.path.join(dst, "main.py")))
            self.assertFalse(os.path.exists(os.path.join(dst, ".git")))
            self.assertFalse(os.path.exists(os.path.join(dst, "tests", "oracle_test.py")))

    def test_protected_review_paths(self) -> None:
        self.assertTrue(is_protected_review_path(".tokensafe/review.json"))
        self.assertTrue(is_protected_review_path("tests/test_auth.py"))
        self.assertTrue(is_protected_review_path("src/foo.test.ts"))
        self.assertFalse(is_protected_review_path("src/auth.py"))


if __name__ == "__main__":
    unittest.main()
