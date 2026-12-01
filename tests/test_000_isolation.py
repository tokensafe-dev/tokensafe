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


if __name__ == "__main__":
    unittest.main()
