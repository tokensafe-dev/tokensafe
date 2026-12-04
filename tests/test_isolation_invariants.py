"""Pins the isolation contract in tests/_isolation.py.

The suite passes or fails depending on ambient state when these invariants
break: a developer's TOKENSAFE_DATA_DIR or licence key decided what the tests
read (green locally, red in CI), and a run without TOKENSAFE_TELEMETRY_DISABLED
could POST to the production cloud.
"""

import os
import unittest

from tokensafe.paths import resolve_data_dir

import tests._isolation as isolation


class IsolationInvariantsTest(unittest.TestCase):
    def setUp(self):
        if os.environ.get("TOKENSAFE_TESTS_REAL_HOME"):
            self.skipTest("isolation opted out via TOKENSAFE_TESTS_REAL_HOME")

    def test_home_is_redirected_away_from_the_developer(self):
        test_home = os.environ.get("TOKENSAFE_TEST_HOME")
        self.assertTrue(test_home, "TOKENSAFE_TEST_HOME must be set by the isolation hook")
        self.assertEqual(os.path.expanduser("~"), test_home)
        self.assertNotEqual(os.environ.get("TOKENSAFE_REAL_HOME"), test_home)

    def test_data_dir_lives_inside_the_test_home(self):
        test_home = os.environ["TOKENSAFE_TEST_HOME"]
        self.assertTrue(
            os.path.abspath(resolve_data_dir()).startswith(os.path.abspath(test_home)),
            f"data dir {resolve_data_dir()!r} escaped {test_home!r}",
        )

    def test_dev_overrides_are_not_inherited(self):
        for key in ("TOKENSAFE_DB_PATH", "TOKENSAFE_LICENSE_KEY", "TOKENSAFE_HOME"):
            self.assertNotIn(key, os.environ, f"{key} leaked from the developer's shell into the suite")

    def test_network_side_effects_are_off(self):
        self.assertEqual(os.environ.get("TOKENSAFE_TELEMETRY_DISABLED"), "1")
        self.assertEqual(os.environ.get("TOKENSAFE_TESTS"), "1")

    def test_isolation_is_idempotent(self):
        before = dict(os.environ)
        isolation.isolate()
        self.assertEqual(dict(os.environ), before, "isolate() must not re-randomize an already isolated run")

    def test_real_home_opt_out_is_documented(self):
        # The escape hatch exists for reproducing a user's bug; if it silently
        # disappeared, anyone debugging a home-dependent issue would be stuck.
        self.assertTrue(isolation.__doc__ and "TOKENSAFE_TESTS_REAL_HOME" in isolation.__doc__)

    def test_no_test_module_binds_the_ledger_path_at_import(self):
        # A module-level assignment runs during discovery, before any test, and
        # then points every MetricsTracker/telemetry ledger in the run at that
        # file — the sibling of the leak that made two delivery suites read
        # another test's database.
        import glob
        import re

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pattern = re.compile(r"^os\.environ(?:\[|\.setdefault\()['\"]TOKENSAFE_(?:DB_PATH|LICENSE_KEY)")
        offenders = []
        for path in sorted(glob.glob(os.path.join(root, "tests", "test_*.py"))):
            with open(path, encoding="utf-8", errors="replace") as handle:
                for number, line in enumerate(handle, 1):
                    if pattern.match(line):
                        offenders.append(f"{os.path.basename(path)}:{number}")
        self.assertEqual(offenders, [], "module-scope env binding leaks into every later test")


if __name__ == "__main__":
    unittest.main()
