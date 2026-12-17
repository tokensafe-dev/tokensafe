"""Release guards: only version-owned files may be dirty before packaging, and
the measured eval gate reads the harness verdict instead of guessing."""

import importlib.util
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


class EvalGateTest(unittest.TestCase):
    """The gate reads the harness verdict; nothing here reaches a provider."""

    def _gate(self, out, code=0):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}), \
             patch.object(release, "_sh", return_value=(code, out)):
            return release.run_eval_gate()

    def test_without_a_key_the_step_says_it_skipped(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}), patch.object(release, "_sh") as run:
            self.assertTrue(release.run_eval_gate())
            run.assert_not_called()

    def test_a_clean_run_passes_with_stderr_after_the_report(self):
        # _sh hands back stdout + stderr: the report is parsed, the rest is left alone.
        self.assertTrue(self._gate(json.dumps({"verdict": {"blocking": [], "warnings": []}}) + "  noise\n"))

    def test_warnings_are_printed_and_do_not_stop_the_release(self):
        report = {"verdict": {"blocking": [], "warnings": [
            "schema_share_of_input = 0.9 over 0.15: schema consolidation"]}}
        self.assertTrue(self._gate(json.dumps(report)))

    def test_a_blocking_finding_stops_the_release(self):
        report = {"verdict": {"blocking": ["no run completed (8 errored) — nothing was measured"],
                              "warnings": []}}
        self.assertFalse(self._gate(json.dumps(report)))

    def test_a_report_without_a_verdict_never_reads_as_a_pass(self):
        # An empty parse used to fall through to "eval gate ran".
        self.assertFalse(self._gate("", code=1))
        self.assertFalse(self._gate("not json at all"))
        self.assertFalse(self._gate(json.dumps({"arms": {"default": {"solved": 0}}})))

    def test_the_release_pipeline_runs_the_gate_when_asked(self):
        with open(os.path.join(REPO, "scripts", "release.py"), encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn("if not run_eval_gate():", source)
        self.assertIn("'TOKENSAFE_EVAL_GATE'", source)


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


if __name__ == "__main__":
    unittest.main()
