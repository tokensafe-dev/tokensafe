"""Wave D of the 2026-12-11 MCP audit: scoped_search modes and scopes.

- `mode='git'` passed the search term as the git command line, so the first
  token ("apply_discount") failed the read-only allowlist and the mode could
  never run. It now validates the command and explains the contract.
- `scope='ext'` and `scope='subfolder'` fell through to an extension rule and
  became the literal extensions ".ext"/".subfolder", so both scanned nothing
  and reported a clean zero.
- The Python walkers ignored .gitignore while the ripgrep path honoured it.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe.scoped_search import ScopedSearch


class ScopeTest(unittest.TestCase):
    def test_ext_means_source_files(self):
        self.assertTrue(ScopedSearch.is_match_file("a.py", "a.py", "ext"))
        self.assertTrue(ScopedSearch.is_match_file("a.ts", "a.ts", "ext"))
        self.assertFalse(ScopedSearch.is_match_file("notes.txt", "notes.txt", "ext"))

    def test_subfolder_accepts_the_directory_it_was_asked_for(self):
        self.assertTrue(ScopedSearch.is_match_file("a.py", "src/a.py", "subfolder"))

    def test_a_literal_extension_still_works(self):
        self.assertTrue(ScopedSearch.is_match_file("a.go", "a.go", ".go"))
        self.assertFalse(ScopedSearch.is_match_file("a.py", "a.py", ".go"))


class _Base(unittest.TestCase):
    def setUp(self):
        quota_ok = {"tier": "team", "max_tokens_monthly": 10_000_000, "is_quota_exceeded": False}
        patcher = patch.object(mcp.LicenseManager, "check_quota", return_value=quota_ok)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = tempfile.mkdtemp(prefix="ts_waved_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        patcher = patch.object(mcp, "_workspace_root", return_value=self.ws)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write("app.py", "apply_discount(1)\n")
        self.write("notes.txt", "apply_discount in prose\n")

    def write(self, name, text):
        path = os.path.join(self.ws, name)
        os.makedirs(os.path.dirname(path), exist_ok=True) or None
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def search(self, **args):
        payload = {"root": self.ws}
        payload.update(args)
        res = mcp.handle_tool_call("scoped_search", payload)
        text = "".join(
            part.get("text", "") for part in (res.get("content") or [])
            if isinstance(part, dict)
        )
        return res, text


class ScopeSearchTest(_Base):
    def test_scope_ext_returns_python(self):
        res, text = self.search(query="apply_discount", scope="ext")
        self.assertFalse(res.get("isError"), text)
        self.assertIn("app.py", text)
        self.assertNotIn("notes.txt", text)

    def test_scope_subfolder_scans(self):
        res, text = self.search(query="apply_discount", scope="subfolder")
        self.assertFalse(res.get("isError"), text)
        self.assertIn("app.py", text)


class GitModeTest(_Base):
    def test_a_search_term_is_refused_with_the_contract(self):
        res, text = self.search(query="apply_discount", mode="git")
        self.assertTrue(res.get("isError"), text)
        self.assertIn("read-only git command", text)
        self.assertIn("log -S", text)

    def test_an_empty_command_is_refused(self):
        res, text = self.search(query="", mode="git")
        self.assertTrue(res.get("isError"), text)


class GitignoreTest(unittest.TestCase):
    def setUp(self):
        if not shutil.which("git"):
            self.skipTest("git is not installed")
        self.ws = tempfile.mkdtemp(prefix="ts_gitignore_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        subprocess.run(["git", "-C", self.ws, "init", "-q"], check=False)
        with open(os.path.join(self.ws, ".gitignore"), "w", encoding="utf-8") as handle:
            handle.write("scratch_ignored.py\n")
        with open(os.path.join(self.ws, "scratch_ignored.py"), "w", encoding="utf-8") as handle:
            handle.write("IGNORED_CANARY = 1\n")
        with open(os.path.join(self.ws, "kept.py"), "w", encoding="utf-8") as handle:
            handle.write("IGNORED_CANARY = 2\n")
        ScopedSearch._GITIGNORE_CACHE.clear()

    def test_the_walker_skips_gitignored_files(self):
        ignored = ScopedSearch._gitignored(self.ws)
        self.assertIn("scratch_ignored.py", ignored)
        self.assertTrue(ScopedSearch._is_gitignored("scratch_ignored.py", ignored))
        self.assertFalse(ScopedSearch._is_gitignored("kept.py", ignored))


if __name__ == "__main__":
    unittest.main()
