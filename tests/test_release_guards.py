"""Release guard: only version-owned files may be dirty before packaging."""

import importlib.util
import os
import unittest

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


if __name__ == "__main__":
    unittest.main()
