"""
Tests for TokenSafe gitignore registration and project clean working tree.
"""

import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.paths import ensure_local_git_exclude, ensure_tokensafe_gitignore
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

            # Check inner .gitignore ignores local artifacts but keeps team/review policies visible
            inner_ignore = os.path.join(proj_tokensafe, ".gitignore")
            self.assertTrue(os.path.isfile(inner_ignore))
            with open(inner_ignore, "r", encoding="utf-8") as f:
                inner_content = f.read()
            self.assertIn("*\n", inner_content)
            self.assertIn("!review.json\n", inner_content)
            self.assertIn("!team.json\n", inner_content)
            self.assertNotIn("!.gitignore", inner_content)

            # Check root .gitignore uses .tokensafe/* (not .tokensafe/) with negations
            with open(root_gitignore, "r", encoding="utf-8") as f:
                root_content = f.read()
            self.assertIn(".tokensafe/*\n", root_content)
            self.assertIn("!.tokensafe/review.json\n", root_content)
            self.assertIn("!.tokensafe/team.json\n", root_content)

            # Re-running is idempotent
            self.assertFalse(ensure_tokensafe_gitignore(tmp_dir))

    def test_git_status_keeps_policies_visible_and_local_files_hidden(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            subprocess.run(["git", "init", "-q", tmp_dir], check=True)
            proj_tokensafe = os.path.join(tmp_dir, ".tokensafe")
            os.makedirs(proj_tokensafe, exist_ok=True)
            for name in ("oumv.json", "mistakes.jsonl", "runtime.json", "review.json", "team.json"):
                with open(os.path.join(proj_tokensafe, name), "w", encoding="utf-8") as f:
                    f.write("{}\n")

            # Local-only exclude path (no root .gitignore)
            self.assertTrue(ensure_local_git_exclude(tmp_dir))
            out = subprocess.run(
                ["git", "-C", tmp_dir, "status", "--porcelain", "-uall"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertEqual(
                sorted(line.strip() for line in out.splitlines()),
                ["?? .tokensafe/review.json", "?? .tokensafe/team.json"],
            )

            # Root .gitignore path
            with open(os.path.join(tmp_dir, ".gitignore"), "w", encoding="utf-8") as f:
                f.write("node_modules/\n")
            self.assertTrue(ensure_tokensafe_gitignore(tmp_dir))
            out = subprocess.run(
                ["git", "-C", tmp_dir, "status", "--porcelain", "-uall"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertEqual(
                sorted(line.strip() for line in out.splitlines()),
                ["?? .gitignore", "?? .tokensafe/review.json", "?? .tokensafe/team.json"],
            )

    def test_upgrades_legacy_auto_generated_templates_only(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            subprocess.run(["git", "init", "-q", tmp_dir], check=True)
            proj_tokensafe = os.path.join(tmp_dir, ".tokensafe")
            os.makedirs(proj_tokensafe, exist_ok=True)
            inner_ignore = os.path.join(proj_tokensafe, ".gitignore")
            with open(inner_ignore, "w", encoding="utf-8") as f:
                f.write("# TokenSafe local runtime artifacts & caches\n*\n!.gitignore\n")
            exclude_path = os.path.join(tmp_dir, ".git", "info", "exclude")
            with open(exclude_path, "w", encoding="utf-8") as f:
                f.write("# TokenSafe local runtime artifacts (local-only, never committed)\n.tokensafe/\n")

            self.assertTrue(ensure_local_git_exclude(tmp_dir))
            with open(inner_ignore, "r", encoding="utf-8") as f:
                inner_content = f.read()
            self.assertIn("!review.json\n", inner_content)
            self.assertNotIn("!.gitignore", inner_content)
            with open(exclude_path, "r", encoding="utf-8") as f:
                excl_content = f.read()
            self.assertIn(".tokensafe/*\n", excl_content)
            self.assertIn("!.tokensafe/review.json\n", excl_content)

            # Custom inner .gitignore must never be overwritten
            custom = "# custom\n*.log\n"
            with open(inner_ignore, "w", encoding="utf-8") as f:
                f.write(custom)
            ensure_local_git_exclude(tmp_dir)
            with open(inner_ignore, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), custom)

    def test_preserves_existing_root_gitignore_entry(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root_gitignore = os.path.join(tmp_dir, ".gitignore")
            original = "node_modules/\n.tokensafe/\n"
            with open(root_gitignore, "w", encoding="utf-8") as f:
                f.write(original)
            self.assertFalse(ensure_tokensafe_gitignore(tmp_dir))
            with open(root_gitignore, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), original)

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
