"""Bounded cleanup of ~/.tokensafe and the guard around the stable link."""

import json
import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe import installer, state_retention
from tokensafe.installer import AgentInstaller, ensure_stable_root
from tokensafe.oumv_home import file_write_lock, lock_path_for


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        env = patch.dict(os.environ, {"TOKENSAFE_HOME": self.home,
                                      "TOKENSAFE_DATA_DIR": os.path.join(self.home, "data")})
        env.start()
        self.addCleanup(env.stop)

    def _age(self, path, days=30):
        stamp = time.time() - days * 86400
        os.utime(path, (stamp, stamp))

    def _file(self, rel, text="", days=30):
        path = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        self._age(path, days)
        return path

    def _tree(self, rel):
        path = os.path.join(self.home, rel)
        os.makedirs(path)
        while path != self.home:
            self._age(path)
            path = os.path.dirname(path)

    def test_only_unusable_state_goes(self):
        old_runtime = self._file("runtimes/a.json", "{}")
        new_runtime = self._file("runtimes/b.json", "{}", days=1)
        recipe = self._file("runtimes/recipes/a.json", "{}")
        old_lock = self._file("locks/a.lock", '{"pid": 999999999, "startedAt": 1, "token": "t"}')
        ownerless = self._file("locks/b.lock")
        self._tree("inject/empty/manifests")
        self._tree("backups/mcp-empty")
        manifest = self._file("inject/used/manifests/next.json", "{}")
        self._age(os.path.join(self.home, "inject", "used"))
        backup = self._file("backups/ws/1_a.py.bak", "x")
        self._age(os.path.join(self.home, "backups", "ws"))

        removed = state_retention.prune_state()

        self.assertEqual(removed["runtimes"], 1)
        self.assertEqual(removed["locks"], 1)
        self.assertFalse(os.path.exists(old_runtime))
        self.assertFalse(os.path.exists(old_lock))
        self.assertFalse(os.path.exists(os.path.join(self.home, "inject", "empty")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "backups", "mcp-empty")))
        for kept in (new_runtime, recipe, ownerless, manifest, backup):
            self.assertTrue(os.path.exists(kept), kept)

    def test_a_held_lock_survives(self):
        target = os.path.join(self.home, "file.py")
        with file_write_lock(target):
            lock = lock_path_for(target)
            self._age(lock)
            state_retention.prune_state()
            with open(lock, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["pid"], os.getpid())

    @unittest.skipIf(os.name == "nt", "fcntl")
    def test_a_flock_holder_keeps_excluding_a_second_process(self):
        """Older releases flock() an empty persistent file whose mtime never moves."""
        import fcntl
        import subprocess
        import sys

        lock = self._file("locks/c.lock")
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl,sys; f=open(sys.argv[1],'r+'); fcntl.flock(f,fcntl.LOCK_EX); "
             "print('held',flush=True); sys.stdin.read()", lock],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            state_retention.prune_state()
            with open(lock, "a") as second, self.assertRaises(BlockingIOError):
                fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            holder.communicate("")

    def test_runs_once_a_day(self):
        os.makedirs(os.path.join(self.home, "data"))
        self.assertIn("runtimes", state_retention.prune_state_daily())
        self.assertEqual(state_retention.prune_state_daily(), {})


@unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
class StableRootTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        env = patch.dict(os.environ, {"TOKENSAFE_HOME": self.home})
        env.start()
        self.addCleanup(env.stop)
        self.released = self._package("released")
        self.link = os.path.join(self.home, "current")
        os.symlink(self.released, self.link)

    def _package(self, name):
        root = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(root, "tokensafe"))
        for rel in ("mcp_config.json", "tokensafe/mcp_server.py"):
            with open(os.path.join(root, rel), "w", encoding="utf-8") as handle:
                handle.write("{}")
        return root

    def _worktree(self):
        root = self._package("worktree")
        with open(os.path.join(root, ".git"), "w", encoding="utf-8") as handle:
            handle.write("gitdir: /elsewhere\n")
        return root

    def test_a_worktree_never_takes_the_link_from_a_release(self):
        self.assertEqual(ensure_stable_root(self._worktree()), self.link)
        self.assertEqual(os.path.realpath(self.link), self.released)

    def test_an_explicit_install_may(self):
        worktree = self._worktree()
        ensure_stable_root(worktree, explicit=True)
        self.assertEqual(os.path.realpath(self.link), worktree)

    def test_a_dangling_link_and_a_new_release_still_move(self):
        newer = self._package("newer")
        ensure_stable_root(newer)
        self.assertEqual(os.path.realpath(self.link), newer)
        shutil.rmtree(newer)
        worktree = self._worktree()
        ensure_stable_root(worktree)
        self.assertEqual(os.path.realpath(self.link), worktree)

    def test_self_heal_does_not_run_from_a_worktree(self):
        with patch.object(installer, "PROJECT_ROOT", self._worktree()):
            self.assertFalse(AgentInstaller.self_heal_needed("99.0.0"))
        with patch.object(installer, "PROJECT_ROOT", self.released):
            self.assertTrue(AgentInstaller.self_heal_needed("99.0.0"))


if __name__ == "__main__":
    unittest.main()
