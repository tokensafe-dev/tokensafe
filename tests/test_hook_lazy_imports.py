try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import os
import subprocess
import sys
import unittest


class HookLazyImportTest(unittest.TestCase):
    """§6: a non-tool hook event must not pay for the guard stack.

    The Claude/ZCode adapters used to import adapter_core (and through it the
    tokenizer + protocol enforcement) at module load, so every run of the hook
    paid for subsystems the event never used. Heavy imports are per event now;
    this fails if one creeps back to module scope.
    """

    def test_postcompact_does_not_load_guard_metrics_or_loop_detector(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import sys;"
            f"sys.path.insert(0, {root!r});"
            "import hooks.claude_code_hook as h;"
            "h.handle('PostCompact', {'session_id': 's', 'transcript_path': '/tmp/none.jsonl'});"
            "loaded = [m for m in ('tokensafe.guard', 'tokensafe.loop_detector', 'tokensafe.metrics', "
            "'tokensafe.tokenizer', 'tokensafe.protocol_enforcement') if m in sys.modules];"
            "print(','.join(loaded))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=root,
            env={**os.environ, "TOKENSAFE_HOME": os.path.join(root, ".hook-test-home")},
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertEqual(result.stdout.strip(), "", f"eager imports: {result.stdout.strip()}")


if __name__ == "__main__":
    unittest.main()
