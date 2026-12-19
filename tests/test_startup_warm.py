"""SessionStart warm-up: detached child, dedup marker, opt-out."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import startup_warm


class TestStartupWarm(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = os.path.join(self._tmp.name, "data")
        self.repo = os.path.join(self._tmp.name, "repo")
        os.makedirs(os.path.join(self.repo, "pkg"), exist_ok=True)
        with open(os.path.join(self.repo, "pkg", "mod.py"), "w", encoding="utf-8") as handle:
            handle.write("def alpha():\n    return 1\n\ndef beta():\n    return alpha() + 1\n")
        self._saved = {
            key: os.environ.get(key)
            for key in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_STARTUP_WARM")
        }
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir
        os.environ.pop("TOKENSAFE_STARTUP_WARM", None)

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_enabled_honours_the_opt_out(self):
        os.environ["TOKENSAFE_STARTUP_WARM"] = "1"
        self.assertTrue(startup_warm.enabled())
        for value in ("0", "false", "off", "NO"):
            os.environ["TOKENSAFE_STARTUP_WARM"] = value
            self.assertFalse(startup_warm.enabled(), value)

    def test_enabled_is_off_under_the_suite_unless_asked(self):
        # A hook run by a test inherits TOKENSAFE_TESTS. With the switch unset
        # its detached child crawled the real checkout into the per-run temp
        # home and re-created that home after the cleanup.
        with patch.dict(os.environ, {"TOKENSAFE_TESTS": "1"}), \
             patch.object(startup_warm.subprocess, "Popen") as popen:
            os.environ.pop("TOKENSAFE_STARTUP_WARM", None)
            self.assertFalse(startup_warm.enabled())
            self.assertFalse(startup_warm.warm_async(self.repo))
            popen.assert_not_called()
            os.environ["TOKENSAFE_STARTUP_WARM"] = "1"
            self.assertTrue(startup_warm.enabled())

    def test_warm_now_builds_the_index_and_writes_the_marker(self):
        graph = MagicMock()
        with patch("tokensafe.graph_engine.GraphEngine.get_instance", graph):
            result = startup_warm.warm_now(self.repo)
        self.assertTrue(result["graph"])
        self.assertGreater(result["fts_indexed"], 0)
        self.assertTrue(os.path.exists(startup_warm._marker_path(self.repo)))
        self.assertTrue(startup_warm._recently_warmed(self.repo))

    def test_warm_now_is_best_effort(self):
        with patch("tokensafe.graph_engine.GraphEngine.get_instance", side_effect=RuntimeError("boom")):
            result = startup_warm.warm_now(self.repo)
        self.assertFalse(result["graph"])
        self.assertIn("boom", result["graph_error"])
        self.assertGreater(result["fts_indexed"], 0)

    def test_warm_async_spawns_a_detached_child_once(self):
        os.environ["TOKENSAFE_STARTUP_WARM"] = "1"
        popen = MagicMock()
        with patch.object(startup_warm.subprocess, "Popen", popen):
            self.assertTrue(startup_warm.warm_async(self.repo))
            # Second call inside the marker window must not spawn again.
            self.assertFalse(startup_warm.warm_async(self.repo))
        self.assertEqual(popen.call_count, 1)
        kwargs = popen.call_args.kwargs
        self.assertEqual(kwargs["stdout"], startup_warm.subprocess.DEVNULL)
        self.assertTrue(kwargs["env"]["PYTHONPATH"])

    def test_warm_async_skips_on_opt_out_and_bad_roots(self):
        popen = MagicMock()
        os.environ["TOKENSAFE_STARTUP_WARM"] = "0"
        with patch.object(startup_warm.subprocess, "Popen", popen):
            self.assertFalse(startup_warm.warm_async(self.repo))
            os.environ.pop("TOKENSAFE_STARTUP_WARM", None)
            self.assertFalse(startup_warm.warm_async(os.path.join(self.tmp_missing(), "nope")))
        self.assertEqual(popen.call_count, 0)

    def test_marker_payload_records_the_run(self):
        graph = MagicMock()
        with patch("tokensafe.graph_engine.GraphEngine.get_instance", graph):
            startup_warm.warm_now(self.repo)
        with open(startup_warm._marker_path(self.repo), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertIn("ts", payload)
        self.assertTrue(payload["result"]["graph"])

    def tmp_missing(self):
        return os.path.join(self._tmp.name, "does-not-exist")


if __name__ == "__main__":
    unittest.main()
