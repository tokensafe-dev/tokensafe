"""Wave E of the 2026-12-11 MCP audit: repo_map targets.

- A folder that only contains repositories was accepted as one project root, so
  `view='graph'` crawled every repo at once and ran past the tool timeout.
- `depth=0` and `depth=-1` were clamped to 1 in silence, so the answer looked
  like the request had been honoured.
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
        self.ws = tempfile.mkdtemp(prefix="ts_wavee_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def make_repo(self, name, marker="pyproject.toml"):
        repo = os.path.join(self.ws, name)
        os.makedirs(repo, exist_ok=True)
        with open(os.path.join(repo, marker), "w", encoding="utf-8") as handle:
            handle.write("[project]\nname = 'x'\n")
        return repo

    def call(self, name, **args):
        res = mcp.handle_tool_call(name, args)
        text = "".join(
            part.get("text", "") for part in (res.get("content") or [])
            if isinstance(part, dict)
        )
        return bool(res.get("isError")), text


class MultiRepoRefusalTest(_Base):
    def test_a_folder_of_repositories_names_them(self):
        self.make_repo("alpha")
        self.make_repo("beta")
        is_error, text = self.call("repo_map", view="graph", project_path=self.ws)
        self.assertTrue(is_error, text)
        self.assertIn("folder of 2 repositories", text)
        self.assertIn("alpha", text)
        self.assertIn("beta", text)

    def test_a_real_project_is_still_accepted(self):
        repo = self.make_repo("solo")
        is_error, text = self.call("repo_map", view="graph", project_path=repo)
        self.assertFalse(is_error, text)

    def test_a_project_that_also_holds_sibling_repos_is_accepted(self):
        repo = self.make_repo("main")
        self.make_repo("main/vendor_repo")
        is_error, text = self.call("repo_map", view="graph", project_path=repo)
        self.assertFalse(is_error, text)


class TreeDepthTest(_Base):
    def test_depth_zero_is_refused(self):
        repo = self.make_repo("solo")
        is_error, text = self.call("repo_map", view="tree", project_path=repo, depth=0)
        self.assertTrue(is_error, text)
        self.assertIn("depth must be >= 1", text)

    def test_a_negative_depth_is_refused(self):
        repo = self.make_repo("solo")
        is_error, text = self.call("repo_map", view="tree", project_path=repo, depth=-1)
        self.assertTrue(is_error, text)

    def test_a_non_integer_depth_is_refused(self):
        repo = self.make_repo("solo")
        is_error, text = self.call("repo_map", view="tree", project_path=repo, depth="deep")
        self.assertTrue(is_error, text)
        self.assertIn("must be an integer", text)

    def test_depth_two_still_lists_files(self):
        repo = self.make_repo("solo")
        is_error, text = self.call("repo_map", view="tree", project_path=repo, depth=2)
        self.assertFalse(is_error, text)
        self.assertIn("pyproject.toml", text)


class ImportersTest(_Base):
    def test_importers_are_reported_for_a_imported_file(self):
        repo = self.make_repo("pkg_repo")
        with open(os.path.join(repo, "base.py"), "w", encoding="utf-8") as handle:
            handle.write("VALUE = 1\n")
        with open(os.path.join(repo, "user.py"), "w", encoding="utf-8") as handle:
            handle.write("from base import VALUE\n\nprint(VALUE)\n")
        is_error, text = self.call("repo_map", view="importers", path="base.py", project_path=repo)
        self.assertFalse(is_error, text)
        self.assertIn("user.py", text)


if __name__ == "__main__":
    unittest.main()
