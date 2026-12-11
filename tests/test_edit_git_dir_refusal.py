"""Wave C of the 2026-12-11 MCP audit: path safety and create/overwrite.

- A hunk rewrote `<repo>/.git/HEAD`: the edit tools enforced system-dir and
  traversal containment but had no notion of version-control state, so an agent
  could plant a hook or break the repository.
- `create` + `overwrite: true` on an existing file answered "Applied 1 file(s)"
  and wrote nothing, because the write loop treated any entry with zero hunks
  as an intentional no-op.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp


class _Base(unittest.TestCase):
    def setUp(self):
        quota_ok = {"tier": "team", "max_tokens_monthly": 10_000_000, "is_quota_exceeded": False}
        patcher = patch.object(mcp.LicenseManager, "check_quota", return_value=quota_ok)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = tempfile.mkdtemp(prefix="ts_wavec_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        patcher = patch.object(mcp, "_workspace_root", return_value=self.ws)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.makedirs(os.path.join(self.ws, ".git", "hooks"), exist_ok=True)
        with open(os.path.join(self.ws, ".git", "HEAD"), "w", encoding="utf-8") as handle:
            handle.write("ref: refs/heads/main\n")

    def path(self, *parts):
        return os.path.join(self.ws, *parts)

    def read(self, *parts):
        with open(self.path(*parts), encoding="utf-8") as handle:
            return handle.read()

    def call(self, **args):
        payload = {"root": self.ws, "verify": "off"}
        payload.update(args)
        res = mcp.handle_tool_call("apply_edits", payload)
        text = "".join(
            part.get("text", "") for part in (res.get("content") or [])
            if isinstance(part, dict)
        )
        return res, text


class VcsStateRefusalTest(_Base):
    def test_git_head_cannot_be_rewritten(self):
        res, text = self.call(edits=[{
            "path": ".git/HEAD",
            "hunks": [{"target": ["ref: refs/heads/main"], "replacement": ["ref: refs/heads/pwned"]}],
        }])
        self.assertTrue(res.get("isError"), text)
        self.assertIn("version-control", text)
        self.assertIn("refs/heads/main", self.read(".git", "HEAD"))

    def test_a_hook_cannot_be_planted(self):
        res, text = self.call(edits=[{
            "path": ".git/hooks/pre-commit",
            "create": "#!/bin/sh\nexit 0\n",
        }])
        self.assertTrue(res.get("isError"), text)
        self.assertFalse(os.path.exists(self.path(".git", "hooks", "pre-commit")))

    def test_ordinary_files_still_edit(self):
        with open(self.path("app.py"), "w", encoding="utf-8") as handle:
            handle.write("value = 1\n")
        res, text = self.call(edits=[{
            "path": "app.py",
            "hunks": [{"target": ["value = 1"], "replacement": ["value = 2"]}],
        }])
        self.assertFalse(res.get("isError"), text)
        self.assertEqual(self.read("app.py"), "value = 2\n")

    def test_the_fixture_repo_context_still_works(self):
        # A file that merely carries a .git-looking segment deep in its name is fine.
        with open(self.path("notes.git.md"), "w", encoding="utf-8") as handle:
            handle.write("alpha\n")
        res, text = self.call(edits=[{
            "path": "notes.git.md",
            "hunks": [{"target": ["alpha"], "replacement": ["beta"]}],
        }])
        self.assertFalse(res.get("isError"), text)
        self.assertEqual(self.read("notes.git.md"), "beta\n")


class CreateOverwriteTest(_Base):
    def test_overwrite_replaces_existing_content(self):
        with open(self.path("notes.txt"), "w", encoding="utf-8") as handle:
            handle.write("first line\nsecond line\n")
        res, text = self.call(edits=[{"path": "notes.txt", "create": "gone\n", "overwrite": True}])
        self.assertFalse(res.get("isError"), text)
        self.assertEqual(self.read("notes.txt"), "gone\n")

    def test_without_overwrite_an_existing_file_is_refused(self):
        with open(self.path("notes.txt"), "w", encoding="utf-8") as handle:
            handle.write("first line\n")
        res, text = self.call(edits=[{"path": "notes.txt", "create": "gone\n"}])
        self.assertTrue(res.get("isError"), text)
        self.assertEqual(self.read("notes.txt"), "first line\n")

    def test_a_new_file_is_created_and_readable(self):
        res, text = self.call(edits=[{"path": "new_mod.py", "create": "X = 1\n"}])
        self.assertFalse(res.get("isError"), text)
        self.assertEqual(self.read("new_mod.py"), "X = 1\n")


if __name__ == "__main__":
    unittest.main()
