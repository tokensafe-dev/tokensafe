"""
Tests for TokenSafe gitignore registration and project clean working tree.
"""

import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.paths import ensure_tokensafe_gitignore
from tokensafe.fts_index import _resolve_fts_db_path


class TestGitignoreGuard(unittest.TestCase):

    def test_ensure_tokensafe_gitignore_creates_inner_and_updates_root(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            proj_tokensafe = os.path.join(tmp_dir, ".tokensafe")
            os.makedirs(proj_tokensafe, exist_ok=True)
            root_gitignore = os.path.join(tmp_dir, ".gitignore")
            with open(root_gitignore, "w", encoding="utf-8") as f:
                f.write("node_modules/\ndist/\n")

            updated = ensure_tokensafe_gitignore(tmp_dir)
            self.assertTrue(updated)

            # Check inner .gitignore
            inner_ignore = os.path.join(proj_tokensafe, ".gitignore")
            self.assertTrue(os.path.isfile(inner_ignore))
            with open(inner_ignore, "r", encoding="utf-8") as f:
                inner_content = f.read()
            self.assertIn("*", inner_content)
            self.assertIn("!.gitignore", inner_content)

            # Check root .gitignore
            with open(root_gitignore, "r", encoding="utf-8") as f:
                root_content = f.read()
            self.assertIn(".tokensafe/", root_content)

    def test_resolve_fts_db_path_stays_in_global_cache(self):
        # The global cache is whatever `resolve_data_dir()` says it is, and a
        # shuffled run can leave `TOKENSAFE_DATA_DIR` pointing at another module's
        # temp dir. Pin it, so the assertion is about the project tree and not
        # about the default `~/.tokensafe` spelling of the path.
        with tempfile.TemporaryDirectory() as project_dir, \
                tempfile.TemporaryDirectory() as data_dir, \
                patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": data_dir}):
            # Even if .tokensafe exists in project, fts.db must NOT be created inside it
            os.makedirs(os.path.join(project_dir, ".tokensafe"), exist_ok=True)
            db_path = _resolve_fts_db_path(project_dir)
            self.assertFalse(db_path.startswith(project_dir))
            self.assertTrue(db_path.startswith(data_dir), db_path)
            self.assertIn("index", db_path)


if __name__ == "__main__":
    unittest.main()
