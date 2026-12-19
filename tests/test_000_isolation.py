"""Runs the home-directory isolation first under `unittest discover tests`
(see tests/_isolation.py) and asserts it took effect."""

import os
import unittest

try:
    from tests import _isolation  # noqa: F401  (package mode)
except ImportError:
    import _isolation  # noqa: F401  (discover mode: tests/ is the top level)


class TestSuiteIsolation(unittest.TestCase):
    def test_home_is_isolated(self):
        if os.environ.get("TOKENSAFE_TESTS_REAL_HOME"):
            self.skipTest("TOKENSAFE_TESTS_REAL_HOME set")
        self.assertEqual(os.path.expanduser("~"), os.environ["TOKENSAFE_TEST_HOME"])
        self.assertNotEqual(os.environ["HOME"], os.environ["TOKENSAFE_REAL_HOME"])

    def test_tempdir_is_per_run(self):
        import tempfile
        if os.environ.get("TOKENSAFE_TESTS_REAL_HOME"):
            self.skipTest("TOKENSAFE_TESTS_REAL_HOME set")
        run_tmp = tempfile.gettempdir()
        self.assertTrue(os.path.basename(run_tmp).startswith("tsr_"), run_tmp)
        self.assertEqual(os.environ["TMPDIR"], run_tmp)
        self.assertTrue(os.environ["TOKENSAFE_TEST_HOME"].startswith(run_tmp))

    def test_tool_caches_stay_outside_the_run_dir(self):
        if os.environ.get("TOKENSAFE_TESTS_REAL_HOME"):
            self.skipTest("TOKENSAFE_TESTS_REAL_HOME set")
        run_tmp = os.path.dirname(os.environ["TOKENSAFE_TEST_HOME"])
        for key in ("GOPATH", "GOCACHE", "npm_config_cache", "PIP_CACHE_DIR"):
            self.assertFalse(os.environ[key].startswith(run_tmp), key)

    def test_force_rmtree_removes_read_only_trees(self):
        import stat
        import tempfile
        from tests._isolation import _force_rmtree
        root = tempfile.mkdtemp()
        leaf = os.path.join(root, "pkg", "mod")
        os.makedirs(leaf)
        with open(os.path.join(leaf, "x.go"), "w") as f:
            f.write("package x\n")
        os.chmod(os.path.join(leaf, "x.go"), stat.S_IRUSR)
        os.chmod(leaf, stat.S_IRUSR | stat.S_IXUSR)
        _force_rmtree(root)
        self.assertFalse(os.path.exists(root))


# A dead run's directory goes at the next start, not six hours later.
class SweepTest(unittest.TestCase):
    def _run_dir(self, base, name, pid=None, age_seconds=0):
        import time
        from tests._isolation import PID_FILE
        path = os.path.join(base, name)
        os.makedirs(path)
        if pid is not None:
            with open(os.path.join(path, PID_FILE), "w", encoding="utf-8") as handle:
                handle.write(str(pid))
        if age_seconds:
            stamp = time.time() - age_seconds
            os.utime(path, (stamp, stamp))
        return path

    def test_the_run_dir_names_its_owner(self):
        import tempfile
        from tests._isolation import PID_FILE, _pid_alive
        # The per-run sandbox is the temp dir isolation chose. In the parallel
        # runner TOKENSAFE_TEST_HOME is a worker/module dir, and the pid is the
        # parent process that created the sandbox, not the worker.
        run_tmp = tempfile.gettempdir()
        self.assertTrue(os.path.basename(run_tmp).startswith("tsr_"), run_tmp)
        with open(os.path.join(run_tmp, PID_FILE), "r", encoding="utf-8") as handle:
            pid = int(handle.read().strip())
        self.assertGreater(pid, 0)
        self.assertTrue(pid == os.getpid() or _pid_alive(pid), pid)

    def test_dead_runs_go_at_once_and_live_ones_stay(self):
        import subprocess
        import sys
        import tempfile
        from tests._isolation import _sweep_stale_runs
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        base = tempfile.mkdtemp()
        dead = self._run_dir(base, "tsr_dead", pid=gone.pid)
        live = self._run_dir(base, "tsr_live", pid=os.getpid())
        # Started by an older checkout: no pid file, may still be running.
        fresh = self._run_dir(base, "tsr_no_pid_running")
        old = self._run_dir(base, "tsr_no_pid_old", age_seconds=7 * 3600)
        foreign = os.path.join(base, "unrelated")
        os.makedirs(foreign)
        _sweep_stale_runs(base)
        self.assertFalse(os.path.exists(dead))
        self.assertTrue(os.path.exists(live))
        self.assertTrue(os.path.exists(fresh))
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(foreign))


if __name__ == "__main__":
    unittest.main()
