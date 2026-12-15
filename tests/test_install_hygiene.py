"""Install hygiene: PATH dedupe and duplicate-channel detection."""

import ctypes
import os
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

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
        # A second Inno tree outside %LOCALAPPDATA% is still an .exe install.
        self.assertEqual(hygiene._channel(r"C:\Program Files\TokenSafe\bin\tokensafe.cmd"), "exe")
        self.assertEqual(hygiene._channel(r"C:\Program Files (x86)\TokenSafe\bin\tokensafe.cmd"), "exe")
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
             patch.object(hygiene, "flush_console_input") as flush, \
             patch.object(hygiene.subprocess, "run", return_value=completed) as run:
            result = hygiene.update_exe(yes=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "installed")
        self.assertEqual(result["version"], "99.0.0")
        flags = run.call_args[0][0]
        self.assertIn("/VERYSILENT", flags)
        self.assertIn("/SUPPRESSMSGBOXES", flags)
        self.assertIs(run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)
        flush.assert_called_once_with()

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

    def test_bare_script_is_not_a_second_launcher(self):
        tmp = tempfile.mkdtemp(prefix="ts_hygiene_")
        self.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
        exe_dir = os.path.join(tmp, "Programs", "TokenSafe", "bin")
        os.makedirs(exe_dir)
        for name in ("tokensafe.cmd", "tokensafe"):
            open(os.path.join(exe_dir, name), "w").close()
        with patch.dict(os.environ, {"PATH": exe_dir}), \
             patch.object(hygiene, "_known_dirs", return_value=[]), \
             patch.object(hygiene, "_probe_version", return_value="5.10.2"):
            found = hygiene.find_installs()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["path"], os.path.join(exe_dir, "tokensafe.cmd"))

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


class SameVersionExeTreeTest(unittest.TestCase):
    def _two_trees(self):
        import shutil
        from tokensafe.version_checker import CURRENT_VERSION
        tmp = tempfile.mkdtemp(prefix="ts_exe_same_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        keep_root = os.path.join(tmp, "Programs", "TokenSafe")
        dup_root = os.path.join(tmp, "Downloads", "TokenSafe-copy")
        for root in (keep_root, dup_root):
            os.makedirs(os.path.join(root, "bin"))
            open(os.path.join(root, "bin", "tokensafe.cmd"), "w").close()
        open(os.path.join(dup_root, "unins000.exe"), "w").close()
        installs = [
            {"path": os.path.join(keep_root, "bin", "tokensafe.cmd"),
             "channel": "exe", "version": CURRENT_VERSION},
            {"path": os.path.join(dup_root, "bin", "tokensafe.cmd"),
             "channel": "exe", "version": CURRENT_VERSION},
        ]
        return keep_root, dup_root, installs

    def test_same_version_duplicate_is_removed_and_the_running_tree_stays(self):
        keep_root, dup_root, installs = self._two_trees()
        calls = []
        completed = type("R", (), {"returncode": 0})()
        with patch.object(hygiene, "find_installs", return_value=installs), \
             patch.object(hygiene, "canonical_bin_dir",
                          return_value=os.path.join(keep_root, "bin")), \
             patch.object(hygiene.subprocess, "run",
                          side_effect=lambda cmd, *a, **k: calls.append(cmd) or completed):
            result = hygiene.dedupe("exe", yes=True)
        self.assertEqual(len(result["removed"]), 1)
        self.assertEqual(result["removed"][0]["reason"], "duplicate")
        self.assertIn(os.path.join(dup_root, "unins000.exe"), calls[0])
        self.assertFalse(any(item["path"] == os.path.join(dup_root, "bin", "tokensafe.cmd")
                             for item in result["kept"]), "a removed tree must not be kept")
        self.assertTrue(any(item["path"].endswith(
            os.path.join("TokenSafe", "bin", "tokensafe.cmd")) for item in result["kept"]))

    def test_the_only_exe_tree_is_never_uninstalled(self):
        import shutil
        tmp = tempfile.mkdtemp(prefix="ts_exe_only_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        root = os.path.join(tmp, "old")
        os.makedirs(os.path.join(root, "bin"))
        open(os.path.join(root, "bin", "tokensafe.cmd"), "w").close()
        open(os.path.join(root, "unins000.exe"), "w").close()
        installs = [{"path": os.path.join(root, "bin", "tokensafe.cmd"),
                     "channel": "exe", "version": "1.0.0"}]
        with patch.object(hygiene, "find_installs", return_value=installs), \
             patch.object(hygiene, "canonical_bin_dir", return_value=""), \
             patch.object(hygiene.subprocess, "run") as run:
            result = hygiene.dedupe("npm", yes=True)
        # dedupe removes duplicates, not the only installed .exe copy.
        self.assertEqual(result["removed"], [])
        run.assert_not_called()


class SetupDownloadsTest(unittest.TestCase):
    def test_classifies_versioned_and_alias_downloads(self):
        import shutil
        from tokensafe.version_checker import CURRENT_VERSION
        tmp = tempfile.mkdtemp(prefix="ts_downloads_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        names = [
            "TokenSafe-Setup-1.0.0.exe",
            f"TokenSafe-Setup-{CURRENT_VERSION}.exe",
            "TokenSafe-Setup.exe",
            "TokenSafe-Setup (1).exe",
            "notes.txt",
        ]
        for name in names:
            open(os.path.join(tmp, name), "w").close()
        found = {os.path.basename(item["path"]): item
                 for item in hygiene.scan_setup_downloads(tmp)}
        self.assertEqual(set(found), {names[0], names[1], names[2], names[3]})
        self.assertTrue(found[names[0]]["stale"])
        self.assertFalse(found[names[1]]["stale"])
        self.assertIsNone(found[names[2]]["stale"])
        self.assertIsNone(found[names[3]]["stale"])

    def test_missing_downloads_dir_is_not_an_error(self):
        self.assertEqual(hygiene.scan_setup_downloads(os.path.join(tempfile.gettempdir(),
                                                                   "ts_no_such_dir")), [])


class FlushConsoleInputTest(unittest.TestCase):
    def test_noop_on_non_windows(self):
        with patch.object(hygiene.os, "name", "posix"):
            self.assertFalse(hygiene.flush_console_input())

    def test_flushes_valid_std_input_handle_on_windows(self):
        kernel32 = MagicMock()
        kernel32.GetStdHandle.return_value = 42
        kernel32.FlushConsoleInputBuffer.return_value = 1
        with patch.object(hygiene.os, "name", "nt"), \
             patch.object(ctypes, "WinDLL", return_value=kernel32, create=True):
            self.assertTrue(hygiene.flush_console_input())
        kernel32.GetStdHandle.assert_called_once_with(0xFFFFFFF6)
        kernel32.FlushConsoleInputBuffer.assert_called_once_with(42)

    def test_returns_false_on_invalid_handle_on_windows(self):
        kernel32 = MagicMock()
        kernel32.GetStdHandle.return_value = ctypes.c_void_p(-1).value
        with patch.object(hygiene.os, "name", "nt"), \
             patch.object(ctypes, "WinDLL", return_value=kernel32, create=True):
            self.assertFalse(hygiene.flush_console_input())
        kernel32.FlushConsoleInputBuffer.assert_not_called()


class SilentExeUpdateReclaimsTheProxyTest(unittest.TestCase):
    """A silent Setup replaces the tree and provisions Python, then skips its
    interactive postinstall console (skipifsilent). `repair` covers MCP, hooks
    and rules; without `proxy on` the daemon kept the old engine and custom
    providers got no model routes, so `tokensafe update` did that part itself."""

    def _run(self, restart_mcp=True, bin_dir=None):
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return type("P", (), {"returncode": 0})()

        with patch.object(hygiene, "canonical_bin_dir", return_value=bin_dir), \
                patch.dict(os.environ, {"TOKENSAFE_PROXY_DISABLED": ""}), \
                patch("tokensafe.installer.subprocess.run", side_effect=fake_run):
            from tokensafe.installer import AgentInstaller
            ran = AgentInstaller._reclaim_after_exe_update(restart_mcp=restart_mcp)
        return ran, calls

    def test_proxy_on_runs_before_the_mcp_restart(self):
        ran, calls = self._run(bin_dir=os.path.join("C:", "app", "bin"))
        self.assertEqual(ran, ["proxy on", "MCP restart"])
        self.assertEqual([args[1:] for args, _ in calls], [["proxy", "on"], ["repair", "--restart-mcp"]])
        self.assertTrue(calls[0][0][0].endswith(os.path.join("bin", "tokensafe.cmd")))
        for _, kwargs in calls:
            self.assertIs(kwargs.get("stdin"), subprocess.DEVNULL)

    def test_no_restart_flag_keeps_the_proxy_step_only(self):
        ran, calls = self._run(restart_mcp=False, bin_dir=os.path.join("C:", "app", "bin"))
        self.assertEqual(ran, ["proxy on"])
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0][1].get("stdin"), subprocess.DEVNULL)

    def test_no_bin_dir_is_not_a_crash(self):
        ran, calls = self._run(bin_dir="")
        self.assertEqual((ran, calls), ([], []))

    def test_create_no_window_is_passed_when_supported(self):
        with patch("tokensafe.installer.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True):
            ran, calls = self._run(restart_mcp=False, bin_dir=os.path.join("C:", "app", "bin"))
        self.assertEqual(ran, ["proxy on"])
        self.assertEqual(calls[0][1].get("creationflags"), 0x08000000)

    def test_self_update_flushes_console_input_before_exit(self):
        from tokensafe.installer import AgentInstaller

        with patch("tokensafe.installer.os.name", "nt"), \
             patch.object(hygiene, "is_exe_install", return_value=True), \
             patch.object(hygiene, "update_exe", return_value={"ok": True, "action": "installed", "version": "5.16.10"}), \
             patch.object(hygiene, "flush_console_input") as flush, \
             patch.object(AgentInstaller, "_reclaim_after_exe_update", return_value=["proxy on"]):
            with self.assertRaises(SystemExit) as ctx:
                AgentInstaller.self_update(yes=True)
        self.assertEqual(ctx.exception.code, 0)
        flush.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
