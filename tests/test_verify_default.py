"""`verify='auto'` by default: an edit and its verdict in one call.

The mechanism existed but agents had to type the command, so it was almost never
used. Two properties matter more than the default itself:

* a red suite is a verdict, not an instruction to throw the caller's work away —
  rolling back is opt-in (`strict_verify`), because a pre-existing failure would
  otherwise delete a correct edit;
* the transport budget must cover the verify, or the edit lands and the caller is
  told the call "could not complete".
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.batch_editor import execute_batch_edits
import tokensafe.mcp_server as mcp
from tokensafe.mcp._shared import VERIFY_MARGIN_SEC


FAILING_TEST = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_fails(self):\n        self.fail('boom')\n\n\nif __name__ == '__main__':\n    unittest.main()\n"

SLOW_TEST = (
    "import time, unittest\n\n\nclass T(unittest.TestCase):\n"
    "    def test_slow(self):\n        time.sleep(3)\n\n\n"
    "if __name__ == '__main__':\n    unittest.main()\n"
)


class TestVerifyDefaultSemantics(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ts_verify_default_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.path = os.path.join(self.ws, "target.py")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("value = 1\n")
        with open(os.path.join(self.ws, "test_failing.py"), "w", encoding="utf-8") as handle:
            handle.write(FAILING_TEST)
        with open(os.path.join(self.ws, "test_slow.py"), "w", encoding="utf-8") as handle:
            handle.write(SLOW_TEST)

    def _edit(self):
        return [{"path": "target.py", "hunks": [{"target": "value = 1", "replacement": ["value = 2"]}]}]

    def test_a_failed_verify_keeps_the_edits_by_default(self):
        res = execute_batch_edits(
            edits=self._edit(),
            verify="python3 -m unittest test_failing",
            verify_timeout_sec=60,
            cwd=self.ws,
        )
        self.assertFalse(res["success"])
        self.assertFalse(res["rolled_back"])
        self.assertTrue(res["edits_kept"])
        self.assertFalse(res["verify"]["passed"])
        self.assertFalse(res["verify"]["rolled_back"])
        self.assertIn("strict_verify=true", res["verify"]["hint"])
        with open(self.path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "value = 2\n")

    def test_strict_verify_restores_the_file(self):
        res = execute_batch_edits(
            edits=self._edit(),
            verify="python3 -m unittest test_failing",
            verify_timeout_sec=60,
            strict_verify=True,
            cwd=self.ws,
        )
        self.assertFalse(res["success"])
        self.assertTrue(res["rolled_back"])
        self.assertFalse(res["edits_kept"])
        self.assertEqual(res["applied_count"], 0)
        with open(self.path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "value = 1\n")

    def test_strict_verify_does_not_clobber_a_concurrent_edit(self):
        # The verify command plays another writer: a doctest rewrites target.py,
        # then fails, so the failed verify triggers the strict rollback.
        with open(os.path.join(self.ws, 'mutator.py'), 'w', encoding='utf-8') as handle:
            handle.write(
                '"""\n'
                '>>> import pathlib; pathlib.Path("target.py").write_text("value = 3")\n'
                '9\n'
                '>>> 1 == 2\n'
                'True\n'
                '"""\n'
            )
        res = execute_batch_edits(
            edits=self._edit(),
            verify="python3 -m doctest mutator.py",
            verify_timeout_sec=60,
            strict_verify=True,
            cwd=self.ws,
        )
        self.assertFalse(res["success"])
        self.assertTrue(res.get("rollback_conflicts"))
        with open(self.path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "value = 3")

    def test_a_timeout_is_also_only_a_verdict(self):
        res = execute_batch_edits(
            edits=self._edit(),
            verify="python3 -m unittest test_slow",
            verify_timeout_sec=1,
            cwd=self.ws,
        )
        self.assertFalse(res["success"])
        self.assertIn("timed out", res["verify"].get("error", ""))
        with open(self.path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "value = 2\n")


class TestVerifyDefaultWiring(unittest.TestCase):
    def test_default_is_on_and_can_be_disabled(self):
        with patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "auto"}):
            self.assertTrue(mcp._verify_default_enabled())
        with patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "off"}):
            self.assertFalse(mcp._verify_default_enabled())

    def test_the_transport_budget_covers_an_implicit_verify(self):
        with patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "auto", "TOKENSAFE_VERIFY_TIMEOUT": "120",
                                     "TOKENSAFE_TOOL_TIMEOUT": "130"}):
            budget = mcp._tool_timeout("apply_edits", {"edits": []})
        self.assertGreaterEqual(budget, 120.0)
        with patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "off"}):
            off_budget = mcp._tool_timeout("apply_edits", {"edits": []})
        self.assertEqual(off_budget, mcp.MCP_TOOL_TIMEOUT)

    def test_an_explicit_timeout_wins(self):
        with patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "auto"}):
            budget = mcp._tool_timeout("apply_edits", {"verify": "python3 -m unittest", "verify_timeout_sec": 15})
        self.assertEqual(budget, 15 + VERIFY_MARGIN_SEC)

    def test_dispatch_turns_a_missing_verify_into_auto(self):
        calls = {}

        def fake_execute(**kwargs):
            calls.update(kwargs)
            return {"success": True, "applied_count": 1, "applied_files": [], "changed_hunks": 1}

        with patch("tokensafe.batch_editor.execute_batch_edits", side_effect=fake_execute), \
             patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "auto", "TOKENSAFE_VERIFY_TIMEOUT": "120",
                                     "TOKENSAFE_TOOL_TIMEOUT": "130"}):
            mcp._dispatch_tool_call("apply_edits", {"edits": [{"path": "x.py", "hunks": []}]})
        self.assertEqual(calls.get("verify"), "auto")
        self.assertEqual(calls.get("verify_timeout_sec"), 120)
        self.assertFalse(calls.get("strict_verify"))

    def test_dispatch_honours_verify_off(self):
        calls = {}

        def fake_execute(**kwargs):
            calls.update(kwargs)
            return {"success": True, "applied_count": 1, "applied_files": [], "changed_hunks": 1}

        with patch("tokensafe.batch_editor.execute_batch_edits", side_effect=fake_execute), \
             patch.dict(os.environ, {"TOKENSAFE_VERIFY_DEFAULT": "auto"}):
            mcp._dispatch_tool_call("apply_edits", {"edits": [{"path": "x.py", "hunks": []}], "verify": "off"})
        self.assertIsNone(calls.get("verify"))


if __name__ == "__main__":
    unittest.main()
