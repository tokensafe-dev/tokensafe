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
        with patch.object(hygiene, "find_installs", return_value=installs):
            result = hygiene.dedupe("exe", yes=False)
        self.assertEqual(result["removed"], [])
        self.assertEqual(len(result["skipped"]), 1)


if __name__ == "__main__":
    unittest.main()
