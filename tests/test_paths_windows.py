"""Windows path semantics, exercised on POSIX CI through ``ntpath``.

The real authority is the ``windows-latest`` job; these tests pin the algorithm
(case folding, separators, drive/UNC roots, prefix-sibling escapes) so a change
that breaks Windows fails here first, not three pushes later.
"""

import ntpath
import os
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.win_paths as wp


class _NtPath:
    """Minimal ntpath-backed stand-in for ``os.path``."""

    sep = "\\"

    def expanduser(self, path):
        return path

    def abspath(self, path):
        return ntpath.abspath(path)

    def realpath(self, path):
        return ntpath.normpath(ntpath.abspath(path))

    def normcase(self, path):
        return ntpath.normcase(path)

    def normpath(self, path):
        return ntpath.normpath(path)

    def commonpath(self, paths):
        return ntpath.commonpath(paths)

    def splitdrive(self, path):
        return ntpath.splitdrive(path)


class WindowsSemanticsTest(unittest.TestCase):
    def setUp(self):
        self.path_patch = patch.object(wp, "_path", _NtPath())
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.name_patch = patch.object(wp.os, "name", "nt")
        self.name_patch.start()
        self.addCleanup(self.name_patch.stop)

    def test_containment_is_case_and_separator_insensitive(self):
        self.assertTrue(wp.is_within(r"C:\Work\App", r"c:\work\app\src\x.ts"))
        self.assertTrue(wp.is_within(r"C:\Work\App", r"C:/Work/App/src/x.ts"))
        self.assertTrue(wp.is_within(r"C:\Work\App", r"C:\Work\App"))

    def test_a_sibling_with_a_shared_prefix_is_not_inside(self):
        self.assertFalse(wp.is_within(r"C:\work\app", r"C:\work\application\x.ts"))
        self.assertFalse(wp.is_within(r"C:\work\repo", r"C:\work\repo-old\x.ts"))

    def test_parent_traversal_is_not_inside(self):
        self.assertFalse(wp.is_within(r"C:\work\app", r"C:\work\app\..\secret.txt"))
        self.assertFalse(wp.is_within(r"C:\work\app", r"C:\work\secret.txt"))

    def test_unc_roots_compare_by_share(self):
        self.assertTrue(wp.is_within(r"\\server\share\app", r"\\server\share\app\src\a.ts"))
        self.assertFalse(wp.is_within(r"\\server\share\app", r"\\server\share\application\a.ts"))
        self.assertFalse(wp.is_within(r"\\server\share\app", r"\\other\share\app\a.ts"))

    def test_extended_length_prefix_is_stripped(self):
        self.assertEqual(wp.norm_key(r"\\?\C:\Work\App"), wp.norm_key(r"C:\Work\App"))

    def test_drive_and_system_roots_are_rejected(self):
        self.assertTrue(wp.is_system_root("C:\\"))
        self.assertTrue(wp.is_system_root(r"C:\Users"))
        self.assertTrue(wp.is_system_root(r"C:\Windows"))
        self.assertFalse(wp.is_system_root(r"C:\work\app"))

    def test_plugin_directories_are_detected_with_backslashes(self):
        self.assertTrue(wp.is_plugin_dir(r"C:\Users\Me\.gemini\config\plugins\tokensafe"))
        self.assertTrue(wp.is_plugin_dir(r"C:\Users\Me\.cursor\extensions\tokensafe"))
        self.assertFalse(wp.is_plugin_dir(r"C:\Users\Me\repos\app"))

    def test_windows_hook_commands_never_use_posix_single_quotes(self):
        command = wp.quote_hook_command([r"C:\Python\python.exe", r"C:\Users\Oleg Savelev\tokensafe\hooks\session_start.py"])
        self.assertNotIn("'", command)
        self.assertIn('"', command)

    def test_executable_resolution_prefers_the_windows_shim(self):
        def fake_which(name):
            return {"npm": None, "npm.cmd": r"C:\nodejs\npm.cmd"}.get(name)

        with patch("shutil.which", side_effect=fake_which):
            self.assertEqual(wp.resolve_executable("npm"), r"C:\nodejs\npm.cmd")


class PosixSemanticsTest(unittest.TestCase):
    def test_prefix_sibling_is_not_inside(self):
        base = tempfile.mkdtemp(prefix="tokensafe_within_")
        app = os.path.join(base, "app")
        sibling = os.path.join(base, "application")
        os.makedirs(app)
        os.makedirs(sibling)
        self.assertTrue(wp.is_within(app, os.path.join(app, "src", "x.py")))
        self.assertFalse(wp.is_within(app, os.path.join(sibling, "x.py")))

    def test_system_and_plugin_dirs_are_rejected(self):
        self.assertTrue(wp.is_plugin_dir(os.path.expanduser("~/.gemini/config/plugins/tokensafe")))
        self.assertTrue(wp.is_plugin_dir(os.path.expanduser("~/.tokensafe/data")))
        self.assertFalse(wp.is_plugin_dir("/Users/me/repos/app"))

    def test_transient_roots_include_the_platform_tempdir(self):
        self.assertTrue(wp.transient_roots())
        self.assertIn(os.path.realpath(tempfile.gettempdir()), [os.path.realpath(p) for p in wp.transient_roots()])


if __name__ == "__main__":
    unittest.main()
