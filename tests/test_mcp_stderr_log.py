"""Server stderr must survive the pipe: <data dir>/mcp.log.

Antigravity 2026-12-06..12 logged "server name tokensafe failed to load: exit
status 1" and "connection closed: calling tools/call" with no traceback
anywhere — the crashing process's stderr died with the pipe it wrote to. The
tee keeps the real stderr working and puts a copy on disk.
"""

import io
import os
import shutil
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.mcp import protocol


class StderrTeeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_mcp_log_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._prev_stderr = sys.stderr
        self._prev_env = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self.tmp

    def tearDown(self):
        sys.stderr = self._prev_stderr
        if self._prev_env is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._prev_env

    def test_stderr_writes_land_in_the_log_and_on_the_stream(self):
        primary = io.StringIO()
        sys.stderr = primary
        protocol._tee_stderr_to_log()
        sys.stderr.write("boom: exit status 1\n")
        sys.stderr.flush()

        self.assertIn("boom: exit status 1", primary.getvalue())
        log_path = os.path.join(self.tmp, "mcp.log")
        self.assertTrue(os.path.exists(log_path), log_path)
        with open(log_path, encoding="utf-8") as handle:
            self.assertIn("boom: exit status 1", handle.read())

    def test_the_tee_is_idempotent(self):
        sys.stderr = io.StringIO()
        protocol._tee_stderr_to_log()
        first = sys.stderr
        protocol._tee_stderr_to_log()
        self.assertIs(sys.stderr, first)

    def test_opt_out_leaves_stderr_alone(self):
        sys.stderr = io.StringIO()
        os.environ["TOKENSAFE_MCP_LOG"] = "0"
        try:
            protocol._tee_stderr_to_log()
        finally:
            os.environ.pop("TOKENSAFE_MCP_LOG", None)
        self.assertFalse(isinstance(sys.stderr, protocol._StderrTee))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "mcp.log")))

    def test_a_broken_primary_stream_does_not_raise(self):
        class _Broken:
            def write(self, _text):
                raise BrokenPipeError("closed")

            def flush(self):
                raise BrokenPipeError("closed")

            encoding = "utf-8"

        sys.stderr = _Broken()
        protocol._tee_stderr_to_log()
        sys.stderr.write("still recorded\n")
        sys.stderr.flush()
        with open(os.path.join(self.tmp, "mcp.log"), encoding="utf-8") as handle:
            self.assertIn("still recorded", handle.read())


if __name__ == "__main__":
    unittest.main()
