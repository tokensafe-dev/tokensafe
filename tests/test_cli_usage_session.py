"""`tokensafe usage --session` reports the context economics of a session.

The ledger has always summed output. What a long session is actually billed for
is different: the peak prompt, every host compaction (which rewrites the prompt
and re-bills it once) and the uncached reads. sess_ba3e8135 peaked at 874,012
tokens, compacted six times and lost 425k tokens to one tool-list change.
"""
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.cli import main
from tokensafe.metrics import MetricsTracker


class TestUsageSessionCLI(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.mkdtemp(prefix="tokensafe_cli_usage_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.data,
            "TOKENSAFE_DB_PATH": os.path.join(self.data, "metrics.db"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        MetricsTracker().upsert_usage(
            session_id="sess_demo",
            agent="zcode",
            model="deepseek-flash",
            source="measured",
            llm_turns=2838,
            tool_calls=3394,
            input_tokens=1_100_000_000,
            cache_read_tokens=1_093_000_000,
            output_tokens=1_829_145,
            reasoning_chars=0,
            visible_chars=10,
            offset=1,
            peak_context_tokens=874_012,
            last_context_tokens=451_797,
            compactions=6,
            miss_tokens=6_548_079,
            miss_events=20,
        )

    def test_json_carries_the_context_fields(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            main(["usage", "--session", "sess_demo", "--json"])
        payload = json.loads(out.getvalue())
        session = payload["session"]
        self.assertEqual(session["peak_context_tokens"], 874_012)
        self.assertEqual(session["last_context_tokens"], 451_797)
        self.assertEqual(session["compactions"], 6)
        self.assertEqual(session["miss_tokens"], 6_548_079)
        self.assertEqual(session["miss_events"], 20)

    def test_text_names_peak_compactions_and_miss_events(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            main(["usage", "--session=sess_demo"])
        text = out.getvalue()
        self.assertIn("peak 874,012", text)
        self.assertIn("compactions 6", text)
        self.assertIn("miss events 20", text)
        self.assertIn("99.4%", text)


if __name__ == "__main__":
    unittest.main()
