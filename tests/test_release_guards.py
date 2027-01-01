"""Release guards: only version-owned files may be dirty before packaging, and
the measured eval gate reads the harness verdict instead of guessing."""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location("release_script", os.path.join(REPO, "scripts", "release.py"))
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


class DirtyGuardTest(unittest.TestCase):
    def test_version_files_are_allowed(self):
        status = " M package.json\n M tokensafe/version_checker.py\n"
        self.assertEqual(release._unexpected_dirty(status, release.VERSION_FILES), [])

    def test_unrelated_edits_are_reported(self):
        status = " M package.json\n M tokensafe/installer.py\n?? tests/test_new.py\n"
        self.assertEqual(
            release._unexpected_dirty(status, release.VERSION_FILES),
            [" M tokensafe/installer.py", "?? tests/test_new.py"],
        )

    def test_build_and_data_outputs_do_not_block(self):
        status = "?? data/metrics.db\n?? dist/pkg.whl\n?? build/tmp\n"
        self.assertEqual(release._unexpected_dirty(status, release.VERSION_FILES), [])

    def test_rename_reports_the_destination(self):
        status = "R  old.py -> new.py\n"
        self.assertEqual(release._unexpected_dirty(status, []), ["R  old.py -> new.py"])

    def test_bytecode_caches_do_not_block(self):
        status = (
            " M internal/__pycache__/__init__.cpython-313.pyc\n"
            "?? internal/qa/__pycache__/test_x.cpython-313-pytest-9.2.0.pyc\n"
            " M tokensafe/mod.pyc\n"
        )
        self.assertEqual(release._unexpected_dirty(status, release.VERSION_FILES), [])

    def test_a_source_file_is_not_mistaken_for_a_cache(self):
        status = " M tokensafe/pycache_loader.py\n"
        self.assertEqual(release._unexpected_dirty(status, []), [" M tokensafe/pycache_loader.py"])


class PackageCompletenessTest(unittest.TestCase):
    """setuptools silently drops a subpackage directory that has no __init__.py;
    5.16.x shipped without tokensafe.format_parsers.compiler_errors because of it."""

    def _tree(self, files):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for rel in files:
            path = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")
        return tmp

    def test_regular_subpackage_passes(self):
        tmp = self._tree([
            "tokensafe/__init__.py",
            "tokensafe/a.py",
            "tokensafe/format_parsers/__init__.py",
            "tokensafe/format_parsers/compiler_errors.py",
        ])
        ok, problems = release.verify_package_completeness(tmp)
        self.assertTrue(ok, problems)

    def test_subpackage_without_init_is_reported(self):
        tmp = self._tree([
            "tokensafe/__init__.py",
            "tokensafe/format_parsers/compiler_errors.py",
        ])
        ok, problems = release.verify_package_completeness(tmp)
        self.assertFalse(ok)
        self.assertTrue(any("format_parsers" in p and "__init__.py" in p for p in problems), problems)

    def test_real_tree_is_complete(self):
        ok, problems = release.verify_package_completeness(REPO)
        self.assertTrue(ok, problems)


class McpServerVersionTest(unittest.TestCase):
    """The MCP handshake version must be the canonical one.

    After the monolith split, SERVER_INFO in tokensafe/mcp/_shared.py carried
    a literal that stayed at 5.16.10 while the facade in mcp_server.py was
    bumped by the release; hosts were told the stale version and the preflight
    check only watched the facade."""

    def test_handshake_version_matches_canonical(self):
        from tokensafe.mcp._shared import SERVER_INFO
        from tokensafe.version_checker import CURRENT_VERSION
        self.assertEqual(SERVER_INFO["version"], CURRENT_VERSION)

    def test_facade_reexports_the_same_server_info(self):
        import tokensafe.mcp_server as facade
        from tokensafe.mcp._shared import SERVER_INFO
        self.assertIs(facade.SERVER_INFO, SERVER_INFO)

    def test_verify_reports_a_hardcoded_mcp_version_literal(self):
        files = [
            "package.json", "pyproject.toml", "plugin.json",
            ".codex-plugin/plugin.json", "kimi.plugin.json",
            ".claude-plugin/plugin.json", ".claude-plugin/marketplace.json",
            "tokensafe/version_checker.py", "tokensafe/mcp_server.py",
            "tokensafe/mcp/_shared.py", "tokensafe/telemetry_sync.py",
            "server.json", "AGENTS.md",
        ]
        version = release.get_current_version()
        with tempfile.TemporaryDirectory() as tmp:
            for rel in files:
                dst = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(os.path.join(REPO, rel), dst)
            shared = os.path.join(tmp, "tokensafe", "mcp", "_shared.py")
            with open(shared, "a", encoding="utf-8") as fh:
                fh.write('\nSTALE = {"name": "tokensafe-mcp", "version": "5.16.10"}\n')
            with patch.object(release, "PROJECT_ROOT", tmp):
                ok, problems = release.verify_version_consistency(version)
        self.assertFalse(ok)
        self.assertTrue(
            any("tokensafe/mcp/_shared.py" in p and "hardcoded" in p for p in problems),
            problems,
        )

    def test_verify_passes_without_the_literal(self):
        version = release.get_current_version()
        ok, problems = release.verify_version_consistency(version)
        self.assertTrue(ok, problems)


class PhaseOneTest(unittest.TestCase):
    """One serial run, on the bumped tree; a red run leaves no bump behind."""

    def _run(self, code, current="1.2.3", target="1.2.4"):
        calls = []
        with patch.object(release, "bump_version", side_effect=lambda v: calls.append(("bump", v))), \
             patch.object(release, "run_suite", return_value=(code, "suite output")) as suite, \
             patch.object(release, "revert_bump", side_effect=lambda v: calls.append(("revert", v))):
            ok = release.bump_and_test(current, target, 60)
        return ok, calls, suite.call_count

    def test_a_green_suite_bumps_once_and_runs_once(self):
        ok, calls, runs = self._run(0)
        self.assertTrue(ok)
        self.assertEqual(calls, [("bump", "1.2.4")])
        self.assertEqual(runs, 1)

    def test_a_red_suite_reverts_the_bump(self):
        ok, calls, runs = self._run(1)
        self.assertFalse(ok)
        self.assertEqual(calls, [("bump", "1.2.4"), ("revert", "1.2.3")])
        self.assertEqual(runs, 1)

    def test_a_resume_run_neither_bumps_nor_reverts(self):
        ok, calls, runs = self._run(1, current="1.2.4", target="1.2.4")
        self.assertFalse(ok)
        self.assertEqual(calls, [])
        self.assertEqual(runs, 1)

    def test_the_whole_script_starts_the_serial_suite_once(self):
        # The second pass (after the bump) doubled Phase 1 for a version-literal change.
        with open(os.path.join(REPO, "scripts", "release.py"), encoding="utf-8") as handle:
            source = handle.read()
        self.assertEqual(source.count('"-m", "unittest", "discover", "tests"'), 1)

    def test_revert_bump_is_the_inverse_of_bump_version(self):
        calls = []
        with patch.object(release, "bump_version", side_effect=lambda v: calls.append(v)), \
             contextlib.redirect_stdout(io.StringIO()) as sink:
            release.revert_bump("1.2.3")
        self.assertEqual(calls, ["1.2.3"])
        self.assertEqual(sink.getvalue(), "")


class ResumeAndDeployOptimizationTest(unittest.TestCase):
    def test_skip_resume_tests_and_build_only_when_tagged_and_partially_shipped(self):
        self.assertTrue(release._should_skip_resume_tests_and_build(True, True, True, False, False))
        self.assertTrue(release._should_skip_resume_tests_and_build(True, True, False, True, False))
        self.assertTrue(release._should_skip_resume_tests_and_build(True, True, False, False, True))
        self.assertFalse(release._should_skip_resume_tests_and_build(False, True, True, True, True))
        self.assertFalse(release._should_skip_resume_tests_and_build(True, False, True, True, True))
        self.assertFalse(release._should_skip_resume_tests_and_build(True, True, False, False, False))

    def test_skip_api_deploy_only_when_already_synced_and_prod_live(self):
        self.assertFalse(release._should_dispatch_api_deploy("already synced", "5.26.4", prod_live_fn=lambda v: v == "5.26.4"))
        self.assertTrue(release._should_dispatch_api_deploy("already synced", "5.26.5", prod_live_fn=lambda v: False))
        self.assertTrue(release._should_dispatch_api_deploy("synced & pushed", "5.26.5", prod_live_fn=lambda v: True))
        self.assertTrue(release._should_dispatch_api_deploy("already synced", "5.26.5", prod_live_fn=lambda v: (_ for _ in ()).throw(RuntimeError("net"))))

    def test_verify_catches_stale_agents_md_rules_marker(self):
        version = release.get_current_version()
        with tempfile.TemporaryDirectory() as tmp:
            for rel in release.VERSION_FILES:
                dst = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(os.path.join(REPO, rel), dst)
            agents_path = os.path.join(tmp, "AGENTS.md")
            txt = open(agents_path, encoding="utf-8").read().replace(f"v{version}", "v0.0.1")
            open(agents_path, "w", encoding="utf-8").write(txt)
            with patch.object(release, "PROJECT_ROOT", tmp):
                ok, problems = release.verify_version_consistency(version)
        self.assertFalse(ok)
        self.assertTrue(any("AGENTS.md" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
