"""Verify verdict cache: a PASS is reused while nothing it covers changed.

The cache exists because the project's test command can cost seconds per edit
(tsc --noEmit on tokensafe-site: 7.84 s). It stores only PASSES, keys them on
the command + the edited files' content + a tree digest, and reports the reuse
so "passed" can never be read as "just ran".
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import verify_cache
from tokensafe.batch_editor import execute_batch_edits


class TestVerifyCacheUnit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved = {k: os.environ.get(k) for k in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_VERIFY_CACHE")}
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp.name
        os.environ.pop("TOKENSAFE_VERIFY_CACHE", None)
        self.base = self._tmp.name

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_key_covers_content_command_and_edit_set(self):
        argv = ["python3", "-m", "pytest"]
        one = verify_cache.key_for(self.base, argv, [{"path": "a.py", "version": "h1"}])
        two = verify_cache.key_for(self.base, argv, [{"path": "a.py", "version": "h2"}])
        other_cmd = verify_cache.key_for(self.base, ["python3", "-m", "unittest"], [{"path": "a.py", "version": "h1"}])
        other_set = verify_cache.key_for(self.base, argv, [{"path": "b.py", "version": "h1"}])
        self.assertNotEqual(one, two)
        self.assertNotEqual(one, other_cmd)
        self.assertNotEqual(one, other_set)

    def test_store_then_lookup_reports_age_and_duration(self):
        key = verify_cache.key_for(self.base, ["t"], [{"path": "a.py", "version": "h"}])
        verify_cache.store(key, 4.25)
        hit = verify_cache.lookup(key)
        self.assertIsNotNone(hit)
        self.assertAlmostEqual(hit["duration_seconds"], 4.25, places=2)
        self.assertGreaterEqual(hit["age_seconds"], 0)

    def test_expired_entry_is_not_a_hit(self):
        key = verify_cache.key_for(self.base, ["t"], [{"path": "a.py", "version": "h"}])
        verify_cache.store(key, 1.0)
        with patch.object(verify_cache, "TTL_SECONDS", 0):
            self.assertIsNone(verify_cache.lookup(key))

    def test_zero_ttl_expires_even_with_identical_clock_tick(self):
        t0 = 1_700_000_000.0
        key = verify_cache.key_for(self.base, ["t"], [{"path": "a.py", "version": "h"}])
        with patch.object(verify_cache.time, "time", return_value=t0):
            verify_cache.store(key, 1.0, real_base=self.base, argv=["t"])
            with patch.object(verify_cache, "TTL_SECONDS", 0):
                self.assertIsNone(verify_cache.lookup(key))
                self.assertIsNone(
                    verify_cache.lookup_semantic(self.base, ["t"], [("a.py", "x = 1", "x = 1  # comment")])
                )
        with patch.object(verify_cache, "TTL_SECONDS", 60):
            with patch.object(verify_cache.time, "time", return_value=t0 + 60.0):
                self.assertIsNone(verify_cache.lookup(key))
                self.assertIsNone(
                    verify_cache.lookup_semantic(self.base, ["t"], [("a.py", "x = 1", "x = 1  # comment")])
                )

    def test_opt_out_disables_lookup_and_store(self):
        key = verify_cache.key_for(self.base, ["t"], [{"path": "a.py", "version": "h"}])
        verify_cache.store(key, 1.0)
        os.environ["TOKENSAFE_VERIFY_CACHE"] = "0"
        self.assertIsNone(verify_cache.lookup(key))
        self.assertFalse(verify_cache.enabled())

    def test_slow_hint_only_above_the_threshold(self):
        with patch.object(verify_cache, "SLOW_SECONDS", 3.0):
            self.assertIsNone(verify_cache.slow_hint(self.base, ["t"], 1.5))
            self.assertAlmostEqual(verify_cache.slow_hint(self.base, ["t"], 7.84), 7.84, places=2)


class TestVerifyCacheInBatchEditor(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._data = tempfile.mkdtemp(prefix="vc_data_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self._data, ignore_errors=True))
        self._saved = {k: os.environ.get(k) for k in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_VERIFY_CACHE")}
        os.environ["TOKENSAFE_DATA_DIR"] = self._data
        os.environ.pop("TOKENSAFE_VERIFY_CACHE", None)
        self.ws = os.path.join(self._tmp.name, "ws")
        os.makedirs(os.path.join(self.ws, "pkg"))
        os.makedirs(os.path.join(self.ws, "tests"))
        open(os.path.join(self.ws, "pkg", "__init__.py"), "w").close()
        self.original = "def value():\n    return 1\n"
        self._write_source(self.original)
        with open(os.path.join(self.ws, "tests", "test_mod.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "import unittest\nfrom pkg.mod import value\n\n\nclass T(unittest.TestCase):\n"
                "    def test_v(self):\n        self.assertEqual(value(), 1)\n"
            )

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _write_source(self, body):
        with open(os.path.join(self.ws, "pkg", "mod.py"), "w", encoding="utf-8") as handle:
            handle.write(body)

    def _apply(self):
        return execute_batch_edits(
            edits=[
                {
                    "path": "pkg/mod.py",
                    "hunks": [{"target": "return 1", "replacement": ["    return 1  # touched"]}],
                }
            ],
            cwd=self.ws,
            verify="python3 -m unittest discover -s tests -q",
        )

    def test_a_repeated_identical_edit_reuses_the_verdict(self):
        first = self._apply()
        self.assertTrue((first.get("verify") or {}).get("passed"))
        self.assertNotIn("reused", first["verify"])
        # A rollback or a retry puts the file back: the same edit now re-applies.
        self._write_source(self.original)
        second = self._apply()
        self.assertTrue(second["verify"].get("reused"), second["verify"])
        self.assertGreaterEqual(int(second["verify"].get("age_seconds") or 0), 0)

    def test_a_different_edit_is_not_reused(self):
        self._apply()
        other = execute_batch_edits(
            edits=[
                {
                    "path": "pkg/mod.py",
                    "hunks": [{"target": "return 1", "replacement": ["    return 2  # different"]}],
                }
            ],
            cwd=self.ws,
            verify="python3 -m unittest discover -s tests -q",
        )
        self.assertNotIn("reused", other["verify"])

    def test_a_failing_run_is_never_stored(self):
        with open(os.path.join(self.ws, "tests", "test_mod.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "import unittest\nfrom pkg.mod import value\n\n\nclass T(unittest.TestCase):\n"
                "    def test_v(self):\n        self.assertEqual(value(), 999)\n"
            )
        first = self._apply()
        self.assertFalse(first["verify"].get("passed"))
        self._write_source(self.original)
        again = self._apply()
        self.assertFalse(again["verify"].get("passed"))
        self.assertNotIn("reused", again["verify"])


if __name__ == "__main__":
    unittest.main()
