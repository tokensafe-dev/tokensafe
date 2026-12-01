"""OUMV backup retention: the newest N per source file, nothing older than the TTL."""

import os
import shutil
import tempfile
import time
import unittest

from unittest.mock import patch

from tokensafe import oumv_home
from tokensafe.oumv_gateway import OUMVGateway


class BackupRetentionTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_backups_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        home = tempfile.mkdtemp(prefix="tokensafe_home_")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        env = patch.dict(os.environ, {"TOKENSAFE_HOME": home}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        # Backups live outside the repo: TOKENSAFE_HOME/backups/<ws_id>/.
        self.backups = oumv_home.backup_dir(self.ws)
        self.assertTrue(self.backups.startswith(os.path.join(home, "backups")))
        os.makedirs(self.backups)

    def _write(self, name, *, age_seconds=0):
        path = os.path.join(self.backups, name)
        with open(path, "wb") as handle:
            handle.write(b"old\n")
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))
        return path

    def test_keeps_the_newest_per_source_and_drops_old_ones(self):
        paths = [self._write(f"digest{index}_app.py.bak", age_seconds=index * 60) for index in range(25)]
        stale = self._write("dead_app.py.bak", age_seconds=40 * 86400)
        unrelated = os.path.join(self.backups, "notes.txt")
        with open(unrelated, "w", encoding="utf-8") as handle:
            handle.write("keep me\n")

        removed = OUMVGateway.prune_backups(self.ws)

        remaining = [path for path in paths if os.path.exists(path)]
        self.assertEqual(len(remaining), 20)
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(unrelated))
        self.assertIn(stale, removed)

    def test_a_missing_directory_is_not_an_error(self):
        empty = tempfile.mkdtemp(prefix="tokensafe_no_backups_")
        self.addCleanup(shutil.rmtree, empty, ignore_errors=True)
        self.assertEqual(OUMVGateway.prune_backups(empty), [])


if __name__ == "__main__":
    unittest.main()
