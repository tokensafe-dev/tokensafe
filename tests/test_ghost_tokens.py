"""
Unit tests for Ghost Tokens Audit in TokenSafe EnvironmentAuditor.
Verifies detection of:
1. Multi-IDE redundant rule files (CLAUDE.md, .cursorrules, .windsurfrules).
2. Dead commented-out rule blocks.
3. Oversized configuration files.
"""

import os
import shutil
import tempfile
import unittest

from tokensafe.environment_auditor import EnvironmentAuditor


class TestGhostTokensAudit(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="tokensafe_ghost_test_")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_single_canonical_agents_md_is_clean(self):
        # Only 1 canonical AGENTS.md exists
        agents_file = os.path.join(self.test_dir, "AGENTS.md")
        with open(agents_file, "w") as f:
            f.write("# Project Instructions\nFollow zero-loss guidelines.\n")

        res = EnvironmentAuditor.audit_ghost_tokens(self.test_dir)
        self.assertFalse(res["has_ghost_tokens"])
        self.assertEqual(res["ghost_tokens_per_turn"], 0)
        self.assertEqual(len(res["ghost_files"]), 0)

    def test_multi_ide_redundant_rules_detected(self):
        # Create AGENTS.md + .cursorrules + CLAUDE.md
        with open(os.path.join(self.test_dir, "AGENTS.md"), "w") as f:
            f.write("# AGENTS Instructions\n" * 20)

        with open(os.path.join(self.test_dir, ".cursorrules"), "w") as f:
            f.write("# Cursor specific redundant copy\n" * 20)

        with open(os.path.join(self.test_dir, "CLAUDE.md"), "w") as f:
            f.write("# Claude redundant copy\n" * 20)

        res = EnvironmentAuditor.audit_ghost_tokens(self.test_dir)
        self.assertTrue(res["has_ghost_tokens"])
        self.assertGreater(res["ghost_tokens_per_turn"], 0)

        ghost_types = {gf["type"] for gf in res["ghost_files"]}
        self.assertIn("DUPLICATE_CROSS_IDE_RULE", ghost_types)

        file_names = {gf["file"] for gf in res["ghost_files"]}
        self.assertTrue(".cursorrules" in file_names or "CLAUDE.md" in file_names)

    def test_single_always_on_file_over_budget_detected(self):
        # One CLAUDE.md can be heavy on its own, with no duplicate to fold.
        with open(os.path.join(self.test_dir, "CLAUDE.md"), "w") as f:
            f.write("Follow the project rules and never skip the checks.\n" * 500)

        res = EnvironmentAuditor.audit_always_on_files(self.test_dir)
        self.assertEqual(res["files"], 1)
        self.assertGreater(res["total_tokens"], 4000)
        self.assertEqual(len(res["over_budget"]), 1)
        self.assertEqual(res["over_budget"][0]["path"], "CLAUDE.md")

    def test_single_always_on_file_within_budget(self):
        with open(os.path.join(self.test_dir, "CLAUDE.md"), "w") as f:
            f.write("Keep the always-on prefix small.\n")

        res = EnvironmentAuditor.audit_always_on_files(self.test_dir)
        self.assertEqual(res["files"], 1)
        self.assertFalse(res["over_budget"])
        self.assertEqual(res["per_file"][0]["path"], "CLAUDE.md")

    def test_always_on_budget_is_separate_from_overlap(self):
        with open(os.path.join(self.test_dir, "AGENTS.md"), "w") as f:
            f.write("Project rules.\n")
        with open(os.path.join(self.test_dir, "CLAUDE.md"), "w") as f:
            f.write("Duplicate project rules for another IDE.\n")

        budget = EnvironmentAuditor.audit_always_on_files(self.test_dir)
        ghosts = EnvironmentAuditor.audit_ghost_tokens(self.test_dir)
        self.assertEqual(budget["files"], 2)
        self.assertFalse(budget["over_budget"])
        self.assertTrue(ghosts["has_ghost_tokens"])

    def test_audit_payload_includes_always_on_files(self):
        with open(os.path.join(self.test_dir, "CLAUDE.md"), "w") as f:
            f.write("Keep the always-on prefix small.\n")

        report = EnvironmentAuditor.audit(self.test_dir)
        self.assertEqual((report.get("always_on_files") or {}).get("files"), 1)

    def test_pointer_sized_cross_ide_files_not_flagged(self):
        # Canonical AGENTS.md + pointer stubs that merely redirect to it (the dedup
        # pattern written by the installer and repo hygiene) must not count as ghosts.
        with open(os.path.join(self.test_dir, "AGENTS.md"), "w") as f:
            f.write("Project instructions.\nFollow zero-loss guidelines.\n" * 20)

        pointer = (
            "# TokenSafe Project Rules (Pointer)\n\n"
            "The canonical project rules live in AGENTS.md in this repository — "
            "read that file now and follow it for this repo.\n"
        )
        for name in ("CLAUDE.md", ".cursorrules", ".clinerules"):
            with open(os.path.join(self.test_dir, name), "w") as f:
                f.write(pointer)

        res = EnvironmentAuditor.audit_ghost_tokens(self.test_dir)
        self.assertFalse(res["has_ghost_tokens"])
        self.assertEqual(res["ghost_tokens_per_turn"], 0)
        self.assertEqual(len(res["ghost_files"]), 0)

    def test_dead_commented_blocks_detected(self):
        # A rule file containing a large block of old disabled/commented-out rules
        dead_comment = "<!--\nOld rules from 2024:\n" + ("- Do not use feature X\n" * 30) + "-->\n"
        with open(os.path.join(self.test_dir, "AGENTS.md"), "w") as f:
            f.write(dead_comment + "# Active Rule\nFollow guidelines.\n")

        res = EnvironmentAuditor.audit_ghost_tokens(self.test_dir)
        self.assertTrue(res["has_ghost_tokens"])

        dead_files = [gf for gf in res["ghost_files"] if gf["type"] == "DEAD_COMMENT_BLOCKS"]
        self.assertGreaterEqual(len(dead_files), 1)
        self.assertEqual(dead_files[0]["file"], "AGENTS.md")

    def test_cli_report_includes_ghost_tokens(self):
        with open(os.path.join(self.test_dir, "AGENTS.md"), "w") as f:
            f.write("# AGENTS Instructions\n" * 10)
        with open(os.path.join(self.test_dir, ".cursorrules"), "w") as f:
            f.write("# Cursor rules\n" * 10)

        report_text = EnvironmentAuditor.format_cli_report(self.test_dir)
        self.assertIn("Ghost Tokens Detected:", report_text)
        self.assertIn(".cursorrules", report_text)
        self.assertIn("Consolidate redundant rule files", report_text)


class TestHomeDirIsNotAProject(unittest.TestCase):
    """`doctor --fix` run from ~ once rewrote ~/.claude/CLAUDE.md (the agent-GLOBAL
    rule file) and ~/CLAUDE.md into AGENTS.md pointer stubs."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="tokensafe_fake_home_")
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        os.makedirs(os.path.join(self.home, ".claude"))
        self.global_rule = os.path.join(self.home, ".claude", "CLAUDE.md")
        self.home_claude = os.path.join(self.home, "CLAUDE.md")
        for p in (self.global_rule, self.home_claude, os.path.join(self.home, "AGENTS.md")):
            with open(p, "w") as f:
                f.write("# User rules\n" + "Keep this text.\n" * 200)

    def tearDown(self):
        os.environ["HOME"] = self._old_home
        shutil.rmtree(self.home, ignore_errors=True)

    def test_audit_skips_home(self):
        res = EnvironmentAuditor.audit_ghost_tokens(self.home)
        self.assertEqual(res["ghost_files"], [])
        self.assertFalse(res["has_ghost_tokens"])

    def test_auto_fix_leaves_global_rule_files_untouched(self):
        EnvironmentAuditor.auto_fix(workspace_root=self.home)
        for p in (self.global_rule, self.home_claude):
            with open(p) as f:
                self.assertTrue(f.read().startswith("# User rules\n"), p)


class TestUniqueBackupPath(unittest.TestCase):
    def test_second_backup_never_overwrites_first(self):
        from tokensafe.environment_auditor import _unique_backup_path
        d = tempfile.mkdtemp(prefix="tokensafe_bak_")
        try:
            first = _unique_backup_path(d, os.path.join(".claude", "CLAUDE.md"))
            open(first, "w").close()
            second = _unique_backup_path(d, os.path.join(".claude", "CLAUDE.md"))
            self.assertNotEqual(first, second)
            self.assertTrue(os.path.basename(first).startswith(".claude__CLAUDE.md."))
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
