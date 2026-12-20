"""
Tests for TokenSafe gitignore registration and project clean working tree.
"""

import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.paths import (
    check_tokensafe_gitignore,
    ensure_local_git_exclude,
    ensure_tokensafe_gitignore,
    format_tokensafe_gitignore_warning,
    upgrade_tokensafe_gitignore,
)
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

    def test_check_tokensafe_gitignore_reports_clean_selective_rules(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            subprocess.run(["git", "init", "-q", tmp_dir], check=True)
            os.makedirs(os.path.join(tmp_dir, ".tokensafe"), exist_ok=True)
            with open(os.path.join(tmp_dir, ".gitignore"), "w", encoding="utf-8") as f:
                f.write("node_modules/\n")
            ensure_tokensafe_gitignore(tmp_dir)
            report = check_tokensafe_gitignore(tmp_dir)
            self.assertTrue(report["checked"])
            self.assertTrue(report["ok"])
            self.assertEqual(report["blocked_committable"], [])
            self.assertEqual(report["exposed_local"], [])

    def test_check_and_upgrade_legacy_root_gitignore(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            subprocess.run(["git", "init", "-q", tmp_dir], check=True)
            os.makedirs(os.path.join(tmp_dir, ".tokensafe"), exist_ok=True)
            root_gitignore = os.path.join(tmp_dir, ".gitignore")
            with open(root_gitignore, "w", encoding="utf-8") as f:
                f.write("node_modules/\n\n# TokenSafe local cache & runtime metrics\n.tokensafe/\n")

            report = check_tokensafe_gitignore(tmp_dir)
            self.assertTrue(report["checked"])
            self.assertFalse(report["ok"])
            self.assertTrue(report["fixable_legacy_root"])
            blocked_paths = [item["path"] for item in report["blocked_committable"]]
            self.assertEqual(blocked_paths, [".tokensafe/review.json", ".tokensafe/team.json"])
            warning = format_tokensafe_gitignore_warning(report)
            self.assertIn(".gitignore:4 (.tokensafe/)", warning)
            self.assertIn("tokensafe doctor --fix", warning)

            # dry-run does not modify disk
            dry = upgrade_tokensafe_gitignore(tmp_dir, dry_run=True)
            self.assertIn(".gitignore", dry["upgraded"])
            self.assertFalse(check_tokensafe_gitignore(tmp_dir)["ok"])

            # real upgrade fixes the legacy block and passes check
            fixed = upgrade_tokensafe_gitignore(tmp_dir, dry_run=False)
            self.assertIn(".gitignore", fixed["upgraded"])
            after = check_tokensafe_gitignore(tmp_dir)
            self.assertTrue(after["ok"])
            self.assertEqual(after["blocked_committable"], [])
            self.assertEqual(after["exposed_local"], [])

    def test_check_reports_manual_blanket_rule_without_rewriting(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            subprocess.run(["git", "init", "-q", tmp_dir], check=True)
            root_gitignore = os.path.join(tmp_dir, ".gitignore")
            manual = "dist/\n.tokensafe/\n"
            with open(root_gitignore, "w", encoding="utf-8") as f:
                f.write(manual)
            report = check_tokensafe_gitignore(tmp_dir)
            self.assertFalse(report["ok"])
            self.assertFalse(report["fixable_legacy_root"])
            self.assertIn("!.tokensafe/review.json", report["recommendation"])
            upgrade_tokensafe_gitignore(tmp_dir)
            with open(root_gitignore, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), manual)

    def test_check_reports_exposed_local_artifacts_and_non_git_dir(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            # Non-git directory is skipped cleanly
            non_git = check_tokensafe_gitignore(tmp_dir)
            self.assertFalse(non_git["checked"])
            self.assertTrue(non_git["ok"])

            # Git repo with .tokensafe/ and no ignore rules flags exposed local files
            subprocess.run(["git", "init", "-q", tmp_dir], check=True)
            os.makedirs(os.path.join(tmp_dir, ".tokensafe"), exist_ok=True)
            report = check_tokensafe_gitignore(tmp_dir)
            self.assertTrue(report["checked"])
            self.assertFalse(report["ok"])
            self.assertIn(".tokensafe/mistakes.jsonl", report["exposed_local"])
            self.assertIn(".tokensafe/oumv.json", report["exposed_local"])

    def test_review_status_and_init_warn_when_review_json_ignored(self):
        import io
        import json
        from contextlib import redirect_stdout
        from tokensafe.commands.review import handle_review

        with tempfile.TemporaryDirectory() as tmp_dir:
            subprocess.run(["git", "init", "-q", tmp_dir], check=True)
            with open(os.path.join(tmp_dir, ".gitignore"), "w", encoding="utf-8") as f:
                f.write(".tokensafe/\n")

            import tokensafe.cli as real_cli
            fake_cli = real_cli
            prev_cwd = os.getcwd()
            try:
                os.chdir(tmp_dir)
                with patch("tokensafe.review_policy.check_access", return_value={"allowed": True, "tier": "team"}):
                    buf_init = io.StringIO()
                    with redirect_stdout(buf_init):
                        handle_review("review", ["review", "init"], fake_cli)
                    self.assertIn(".tokensafe/review.json is ignored by .gitignore:1 (.tokensafe/)", buf_init.getvalue())

                    buf_status = io.StringIO()
                    with redirect_stdout(buf_status):
                        handle_review("review", ["review", "status"], fake_cli)
                    self.assertIn(".tokensafe/review.json is ignored by .gitignore:1 (.tokensafe/)", buf_status.getvalue())

                    buf_json = io.StringIO()
                    with redirect_stdout(buf_json):
                        handle_review("review", ["review", "status", "--json"], fake_cli)
                    payload = json.loads(buf_json.getvalue())
                    self.assertIn("gitignore", payload)
                    self.assertFalse(payload["gitignore"]["ok"])
            finally:
                os.chdir(prev_cwd)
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
