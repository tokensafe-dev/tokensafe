"""Install hygiene: PATH dedupe and duplicate-channel detection."""

import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import install_hygiene as hygiene


class MergePathTest(unittest.TestCase):
    def test_existing_entry_moves_to_the_front_without_duplicates(self):
        self.assertEqual(
            hygiene.merge_path(r"C:\old;%LOCALAPPDATA%\Programs\TokenSafe\bin;C:\other",
                               r"%LOCALAPPDATA%\Programs\TokenSafe\bin"),
            r"%LOCALAPPDATA%\Programs\TokenSafe\bin;C:\old;C:\other",
        )

    def test_new_entry_is_prepended(self):
        self.assertEqual(hygiene.merge_path("a;b", "x"), "x;a;b")

    def test_empty_path(self):
        self.assertEqual(hygiene.merge_path("", "x"), "x")


class ChannelTest(unittest.TestCase):
    def test_channels(self):
        self.assertEqual(hygiene._channel(r"C:\Users\a\AppData\Local\Programs\TokenSafe\bin\tokensafe.cmd"), "exe")
        self.assertEqual(hygiene._channel(r"C:\Users\a\AppData\Roaming\npm\tokensafe.cmd"), "npm")
        self.assertEqual(hygiene._channel(r"C:\Python312\Scripts\tokensafe.exe"), "pip")
        self.assertEqual(hygiene._channel(r"C:\Users\a\.local\bin\tokensafe"), "git")


class ExeUpdateTest(unittest.TestCase):
    def test_offline_check_is_not_reported_as_current(self):
        """An unreachable API must not claim "up to date": a client on a slow
        link believed it was current while GitHub had a newer Setup."""
        with patch.object(hygiene, "is_exe_install", return_value=True), \
             patch.object(hygiene, "_latest_version", return_value=""), \
             patch.object(hygiene, "_download") as download:
            result = hygiene.update_exe(yes=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["action"], "check-failed")
        download.assert_not_called()

    def test_up_to_date_does_not_download(self):
        from tokensafe.version_checker import CURRENT_VERSION
        with patch.object(hygiene, "is_exe_install", return_value=True), \
             patch.object(hygiene, "_latest_version", return_value=CURRENT_VERSION), \
             patch.object(hygiene, "_download") as download:
            result = hygiene.update_exe(yes=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "up-to-date")
        download.assert_not_called()

    def test_non_interactive_requires_yes(self):
        with patch.object(hygiene, "is_exe_install", return_value=True), \
             patch.object(hygiene, "_latest_version", return_value="99.0.0"), \
             patch.object(hygiene.sys.stdin, "isatty", return_value=False):
            result = hygiene.update_exe(yes=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["action"], "confirmation-required")

    def test_download_and_silent_install(self):
        def fake_download(_url, dest):
            with open(dest, "wb") as handle:
                handle.write(b"MZ" + b"\0" * 1_100_000)

        completed = type("R", (), {"returncode": 0})()
        with patch.object(hygiene, "is_exe_install", return_value=True), \
             patch.object(hygiene, "_latest_version", return_value="99.0.0"), \
             patch.object(hygiene, "_download", side_effect=fake_download), \
             patch.object(hygiene.subprocess, "run", return_value=completed) as run:
            result = hygiene.update_exe(yes=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "installed")
        self.assertEqual(result["version"], "99.0.0")
        flags = run.call_args[0][0]
        self.assertIn("/VERYSILENT", flags)
        self.assertIn("/SUPPRESSMSGBOXES", flags)

    def test_rejects_a_non_pe_download(self):
        def fake_download(_url, dest):
            with open(dest, "wb") as handle:
                handle.write(b"<html>" + b"\0" * 1_100_000)

        with patch.object(hygiene, "is_exe_install", return_value=True), \
             patch.object(hygiene, "_latest_version", return_value="99.0.0"), \
             patch.object(hygiene, "_download", side_effect=fake_download):
            result = hygiene.update_exe(yes=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["action"], "invalid-download")


class FindInstallsTest(unittest.TestCase):
    def test_finds_each_launcher_on_path(self):
        tmp = tempfile.mkdtemp(prefix="ts_hygiene_")
        self.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
        exe_dir = os.path.join(tmp, "Programs", "TokenSafe", "bin")
        npm_dir = os.path.join(tmp, "npm")
        os.makedirs(exe_dir)
        os.makedirs(npm_dir)
        for path in (os.path.join(exe_dir, "tokensafe.cmd"), os.path.join(npm_dir, "tokensafe.cmd")):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("@echo off\n")
        with patch.dict(os.environ, {"PATH": exe_dir + os.pathsep + npm_dir}), \
             patch.object(hygiene, "_known_dirs", return_value=[]), \
             patch.object(hygiene, "_probe_version", return_value="5.9.1"):
            found = hygiene.find_installs()
        self.assertEqual(len(found), 2)
        channels = {item["channel"] for item in found}
        self.assertIn("exe", channels)
        # The temp npm dir is not the real %APPDATA%\npm, so it stays "other";
        # _channel() itself is covered by ChannelTest.

    def test_dedupe_dry_run_never_uninstalls(self):
        installs = [
            {"path": r"C:\A\tokensafe.cmd", "channel": "exe", "version": "5.9.1"},
            {"path": r"C:\B\tokensafe.cmd", "channel": "npm", "version": "5.0.10"},
        ]
        with patch.object(hygiene, "find_installs", return_value=installs), \
             patch.object(hygiene.sys.stdin, "isatty", return_value=False):
            result = hygiene.dedupe("exe", yes=False)
        self.assertEqual(result["removed"], [])
        self.assertEqual(len(result["skipped"]), 1)


class OlderExeTreeTest(unittest.TestCase):
    def _tree(self, version: str):
        import shutil
        tmp = tempfile.mkdtemp(prefix="ts_exe_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        keep_bin = os.path.join(tmp, "new", "bin")
        old_bin = os.path.join(tmp, "old", "bin")
        os.makedirs(keep_bin)
        os.makedirs(old_bin)
        keep = os.path.join(keep_bin, "tokensafe.cmd")
        old = os.path.join(old_bin, "tokensafe.cmd")
        for path in (keep, old):
            open(path, "w").close()
        open(os.path.join(tmp, "old", "unins000.exe"), "w").close()
        installs = [
            {"path": keep, "channel": "exe", "version": "5.9.14"},
            {"path": old, "channel": "exe", "version": version},
        ]
        return tmp, installs

    def test_older_second_exe_tree_is_removed_with_yes(self):
        from tokensafe.version_checker import CURRENT_VERSION
        tmp, installs = self._tree("1.0.0")
        calls = []
        completed = type("R", (), {"returncode": 0})()
        with patch.object(hygiene, "find_installs", return_value=installs), \
             patch.object(hygiene, "canonical_bin_dir", return_value=os.path.join(tmp, "new", "bin")), \
             patch.object(hygiene.subprocess, "run", side_effect=lambda cmd, *a, **k: calls.append(cmd) or completed):
            result = hygiene.dedupe("exe", yes=True)
        self.assertEqual(len(result["removed"]), 1)
        self.assertIn(os.path.join(tmp, "old", "unins000.exe"), calls[0])
        self.assertIn("/VERYSILENT", calls[0])
        # The canonical tree is never touched.
        self.assertTrue(any(item["path"].endswith(os.path.join("new", "bin", "tokensafe.cmd"))
                            for item in result["kept"]))

    def test_newer_second_exe_tree_is_kept(self):
        tmp, installs = self._tree("99.0.0")
        with patch.object(hygiene, "find_installs", return_value=installs), \
             patch.object(hygiene, "canonical_bin_dir", return_value=os.path.join(tmp, "new", "bin")), \
             patch.object(hygiene.subprocess, "run") as run:
            result = hygiene.dedupe("exe", yes=True)
        self.assertEqual(result["removed"], [])
        run.assert_not_called()

    def test_interactive_confirmation_removes_the_old_tree(self):
        tmp, installs = self._tree("1.0.0")
        completed = type("R", (), {"returncode": 0})()
        with patch.object(hygiene, "find_installs", return_value=installs), \
             patch.object(hygiene, "canonical_bin_dir", return_value=os.path.join(tmp, "new", "bin")), \
             patch.object(hygiene.sys.stdin, "isatty", return_value=True), \
             patch("builtins.input", return_value="y"), \
             patch.object(hygiene.subprocess, "run", return_value=completed):
            result = hygiene.dedupe("exe", yes=False)
        self.assertEqual(len(result["removed"]), 1)


if __name__ == "__main__":
    unittest.main()
