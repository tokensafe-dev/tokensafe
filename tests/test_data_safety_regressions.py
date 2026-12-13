"""Regression tests for user-data safety findings: Kimi config uninstall,
unparsable JSON configs, backup rotation, command rewrites that changed a
command's meaning, i18n catalog staleness and CRLF, sitecustomize chaining."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tokensafe import installer
from tokensafe.installer import AgentInstaller
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe import i18n_catalog
from tokensafe.auto_inject import _SITECUSTOMIZE


class _TmpHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()


class TestKimiConfig(_TmpHome):
    USER_TABLES = '[mcp]\nenabled = true\n\n[ui]\ntheme = "dark"\n'

    def test_uninstall_keeps_tables_after_the_hooks(self):
        cfg = os.path.join(self.home, ".kimi-code", "config.toml")
        os.makedirs(os.path.dirname(cfg))
        with open(cfg, "w", encoding="utf-8") as f:
            f.write('model = "k2"\n')
        with patch.object(installer, "HOME", self.home):
            ok, _ = AgentInstaller.install_hooks_config("kimi")
            self.assertTrue(ok)
            with open(cfg, "a", encoding="utf-8") as f:
                f.write("\n" + self.USER_TABLES + '\n[[hooks]]\nevent = "Stop"\ncommand = "my-own-hook"\n')
            ok, msg = AgentInstaller.uninstall_hooks_config("kimi")
        self.assertTrue(ok, msg)
        with open(cfg, encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("kimi_hook.py", text)
        self.assertIn('model = "k2"', text)
        self.assertIn('[ui]\ntheme = "dark"', text)
        self.assertIn("[mcp]\nenabled = true", text)
        self.assertIn('command = "my-own-hook"', text)

    def test_unparsable_mcp_json_is_left_untouched(self):
        mcp = os.path.join(self.home, "mcp.json")
        with open(mcp, "w", encoding="utf-8") as f:
            f.write('{"mcpServers": {"mine": {},}')  # trailing comma
        info = dict(installer.AGENTS_REGISTRY["kimi"])
        info.update(
            config_path=mcp,
            installed_json_path=os.path.join(self.home, "installed.json"),
            managed_plugin_path=os.path.join(self.home, "managed"),
            skills_path=os.path.join(self.home, "skills"),
            agents_md_path=os.path.join(self.home, "AGENTS.md"),
        )
        with patch.dict(installer.AGENTS_REGISTRY, {"kimi": info}):
            ok, _ = AgentInstaller.install_mcp_config("kimi")
        self.assertFalse(ok)
        with open(mcp, encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"mcpServers": {"mine": {},}')


class TestBackupRotation(_TmpHome):
    def test_original_survives_repeated_runs(self):
        cfg = os.path.join(self.home, "settings.json")
        for content in ("original", "after-1", "after-1", "after-2"):
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(content)
            AgentInstaller._backup_config(cfg)
        def read(p):
            with open(p, encoding="utf-8") as f:
                return f.read()
        self.assertEqual(read(cfg + ".backup"), "after-2")
        self.assertEqual(read(cfg + ".backup.1"), "after-1")
        self.assertEqual(read(cfg + ".backup.2"), "original")
        self.assertFalse(os.path.exists(cfg + ".backup.3"))

    def test_rotation_is_bounded(self):
        cfg = os.path.join(self.home, "c.json")
        for i in range(AgentInstaller.BACKUP_KEEP + 3):
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(str(i))
            AgentInstaller._backup_config(cfg)
        backups = [n for n in os.listdir(self.home) if n.startswith("c.json.backup")]
        self.assertEqual(len(backups), AgentInstaller.BACKUP_KEEP)

    def test_snapshot_directory_is_not_treated_as_a_backup(self):
        """`<config>.backup.2/` is the user's snapshot, not our file.

        os.replace onto a directory raises IsADirectoryError, which aborted the
        whole rotation: the config was rewritten with no backup at all.
        """
        cfg = os.path.join(self.home, "settings.json")
        snapshot = cfg + ".backup.2"
        os.makedirs(snapshot)
        with open(os.path.join(snapshot, "keep.json"), "w", encoding="utf-8") as f:
            f.write("mine")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("original")
        AgentInstaller._backup_config(cfg)
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("after-1")
        AgentInstaller._backup_config(cfg)

        self.assertTrue(os.path.isdir(snapshot), "the snapshot directory must survive")
        with open(os.path.join(snapshot, "keep.json"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "mine")
        with open(cfg + ".backup", encoding="utf-8") as f:
            self.assertEqual(f.read(), "after-1")
        with open(cfg + ".backup.1", encoding="utf-8") as f:
            self.assertEqual(f.read(), "original")


class TestRewritesKeepMeaning(unittest.TestCase):
    def rewrite(self, cmd):
        return CommandSanitizer.sanitize(cmd)[0]

    def test_pip_install_is_not_treated_as_pytest(self):
        self.assertNotIn("--tb", self.rewrite("python -m pip install pytest") or "")
        self.assertIn("--tb=short", self.rewrite("python3 -m pytest tests"))

    def test_find_still_finds_dotfiles(self):
        out = self.rewrite("find . -name .env")
        self.assertNotIn("'*/.*'", out or "")
        self.assertIn("'*/node_modules/*'", out)
        self.assertIsNone(self.rewrite("find . -name x -print"))

    def test_git_diff_status_modes_see_lockfiles(self):
        for cmd in ("git diff --quiet", "git diff --exit-code", "git diff --name-only", "git diff --stat"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.rewrite(cmd))
        self.assertIn(":!package-lock.json", self.rewrite("git diff"))

    def test_git_log_reverse_and_ranges_are_not_capped(self):
        for cmd in ("git log --reverse", "git log main..HEAD", "git log --since=2.weeks"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.rewrite(cmd))
        self.assertIn("-n 10", self.rewrite("git log"))

    def test_ls_keeps_hidden_files(self):
        # Long listings are intentionally not rewritten: -lh -> -1 -p dropped
        # -h/-l/-F and changed the answer to "how big is this file?".
        self.assertIsNone(self.rewrite("ls -la"))
        self.assertIsNone(self.rewrite("ls -lA src"))
        self.assertIsNone(self.rewrite("ls -l"))

    def test_curl_fail_keeps_its_exit_code(self):
        for cmd in ("curl -sf https://x.example", "curl -fsSL https://x.example", "curl --fail https://x.example"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.rewrite(cmd))
        self.assertIn("| head -c 4096", self.rewrite("curl -s https://x.example"))
        self.assertIn("| head -c 4096", self.rewrite("curl -d f https://x.example"))


class TestI18nCatalog(_TmpHome):
    def _write(self, rel, text):
        path = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return path

    def setUp(self):
        super().setUp()
        i18n_catalog.clear_cache()
        self._write("en/common.json", '{\n  "a": "Hello",\n  "b": "Bye"\n}\n')

    def test_in_place_edit_is_not_reverted_by_apply(self):
        path = self._write("de/common.json", '{\n  "a": "Hallo",\n  "b": "Bye"\n}\n')
        i18n_catalog.load_locale(self.home, "de")
        # Same directory mtime, new file content (an editor save).
        dir_mtime = os.stat(os.path.dirname(path)).st_mtime_ns
        self._write("de/common.json", '{\n  "a": "Hallo!",\n  "b": "Bye"\n}\n')
        os.utime(os.path.dirname(path), ns=(dir_mtime, dir_mtime))
        i18n_catalog.apply(self.home, "de", {"b": "Tschuess"})
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data, {"a": "Hallo!", "b": "Tschuess"})

    def test_crlf_is_preserved(self):
        path = self._write("de/common.json", '{\r\n  "a": "Hallo",\r\n  "b": "Bye"\r\n}\r\n')
        i18n_catalog.apply(self.home, "de", {"b": "Tschuess"})
        with open(path, "rb") as f:
            raw = f.read()
        self.assertEqual(raw, b'{\r\n  "a": "Hallo",\r\n  "b": "Tschuess"\r\n}\r\n')


class TestSitecustomizeChaining(_TmpHome):
    def test_shadowed_sitecustomize_still_runs(self):
        hook = os.path.join(self.home, "hook")
        user = os.path.join(self.home, "user")
        os.makedirs(hook)
        os.makedirs(user)
        with open(os.path.join(hook, "sitecustomize.py"), "w", encoding="utf-8") as f:
            f.write(_SITECUSTOMIZE)
        with open(os.path.join(user, "sitecustomize.py"), "w", encoding="utf-8") as f:
            f.write("import builtins\nbuiltins.USER_SITECUSTOMIZE = True\n")
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([hook, user]))
        env.pop("TOKENSAFE_OUMV_AUTOMOUNT", None)
        out = subprocess.run(
            [sys.executable, "-c", "import builtins; print(getattr(builtins, 'USER_SITECUSTOMIZE', False))"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(out.stdout.strip(), "True", out.stderr)


if __name__ == "__main__":
    unittest.main()
