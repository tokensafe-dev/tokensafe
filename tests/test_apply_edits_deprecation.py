"""The string form of `replacement` is deprecated: visible note + counted event.

The form is still applied in 5.14.1 (removed in 5.15), but it is the one that makes
the host reject the whole call before TokenSafe sees it, so every use must be
visible to the agent and counted for the panel.
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import metrics as metrics_mod
from tokensafe.batch_editor import execute_batch_edits
from tokensafe.mcp_server import handle_tool_call


class TestStringReplacementDeprecation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self._tmp.name, "data")
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.file = os.path.join(self._tmp.name, "app.py")
        self._write("def f():\n    return 1\n")
        self.events = []

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._saved
        metrics_mod._INITIALIZED_METRICS_DBS.clear()

    def _write(self, body):
        with open(self.file, "w", encoding="utf-8") as handle:
            handle.write(body)

    def _read(self):
        with open(self.file, encoding="utf-8") as handle:
            return handle.read()

    def _apply(self, replacement):
        calls = []

        original = metrics_mod.MetricsTracker.record_event

        def spy(self_, *args, **kwargs):
            calls.append(kwargs.get("event_type") or (args[1] if len(args) > 1 else ""))
            return original(self_, *args, **kwargs)

        with patch.object(metrics_mod.MetricsTracker, "record_event", spy):
            result = handle_tool_call(
                "apply_edits",
                {
                    "edits": [{"path": "app.py", "hunks": [{"target": "return 1", "replacement": replacement}]}],
                    "root": self._tmp.name,
                    "verify": "off",
                },
            )
        return "".join(block.get("text", "") for block in result["content"]), calls

    def test_string_form_applies_with_a_visible_deprecation_note(self):
        # This test IS about the 5.14.1 warning, so it asks for that policy
        # explicitly instead of depending on the default staying "warn".
        from tokensafe import batch_editor

        self._write("def f():\n    return 1\n")
        with patch.object(batch_editor, "STRING_REPLACEMENT_POLICY", "warn"):
            text, calls = self._apply("    return 2")
        self.assertIn("deprecated: send an array of lines", text)
        self.assertIn("rejected from 5.15", text)
        self.assertIn("STRING_REPLACEMENT", calls)
        self.assertIn("return 2", self._read())

    def test_array_form_is_silent(self):
        self._write("def f():\n    return 1\n")
        text, calls = self._apply(["    return 2"])
        self.assertNotIn("deprecated: send an array of lines", text)
        self.assertNotIn("STRING_REPLACEMENT", calls)
        self.assertIn("return 2", self._read())

    def test_rejection_path_is_ready_for_5_15(self):
        # 5.15 flips the policy; the rejection and its recipe are tested now so
        # that release is a one-line default change.
        from tokensafe import batch_editor

        self._write("def f():\n    return 1\n")
        with patch.object(batch_editor, "STRING_REPLACEMENT_POLICY", "reject"):
            result = execute_batch_edits(
                [{"path": "app.py", "hunks": [{"target": "return 1", "replacement": "    return 2"}]}],
                cwd=self._tmp.name,
            )
        self.assertFalse(result["success"])
        self.assertIn("must be an array of lines", result["error"])
        self.assertIn("replacement_file", result["error"])
        self.assertIn("return 1", self._read())

    def test_the_array_form_applies_under_the_strict_policy(self):
        """The flip must reject the string form and nothing else.

        Without this, "reject" could be shipping a policy that also breaks the
        documented array shape — the failure mode the planners had.
        """
        from tokensafe import batch_editor

        self._write("def f():\n    return 1\n")
        with patch.object(batch_editor, "STRING_REPLACEMENT_POLICY", "reject"):
            result = execute_batch_edits(
                [{"path": "app.py", "hunks": [{"target": "return 1", "replacement": ["    return 3"]}]}],
                cwd=self._tmp.name,
            )
        self.assertTrue(result["success"], result)
        self.assertIn("return 3", self._read())
        self.assertNotIn("STRING_REPLACEMENT", result.get("warnings") or [])

    def test_the_env_switch_selects_the_policy(self):
        """`TOKENSAFE_STRING_REPLACEMENT_POLICY=reject` is how the suite proves
        the 5.15 flip safe before it lands; an unset value must stay 'warn'.

        Each probe runs in a fresh interpreter: reloading batch_editor in this
        process leaves stale class references in every module that imported from
        it and breaks unrelated tests.
        """
        import os
        import subprocess
        import sys

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        probe = "import tokensafe.batch_editor as b; print(b.STRING_REPLACEMENT_POLICY)"

        def policy_with(value):
            env = dict(os.environ)
            env.pop("TOKENSAFE_STRING_REPLACEMENT_POLICY", None)
            if value is not None:
                env["TOKENSAFE_STRING_REPLACEMENT_POLICY"] = value
            env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
            out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env, cwd=root)
            self.assertEqual(out.returncode, 0, out.stderr)
            return out.stdout.strip()

        self.assertEqual(policy_with("reject"), "reject")
        self.assertEqual(policy_with("WARN"), "warn")
        self.assertEqual(policy_with(None), "warn")


if __name__ == "__main__":
    unittest.main()
