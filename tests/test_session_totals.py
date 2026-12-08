"""Session totals survive event pruning (conversation_totals)."""

import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.adapter_core import record_turn_start
from tokensafe.metrics import MetricsTracker


class SessionTotalsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_conv_totals_")
        self.db = os.path.join(self.tmp, "metrics.db")
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": os.path.join(self.tmp, "data"),
            "TOKENSAFE_DB_PATH": self.db,
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_session_total_survives_event_pruning(self):
        tracker = MetricsTracker(db_path=self.db)
        record_turn_start(tracker, "convA", root=self.tmp, agent="antigravity", prompt_hash="a")
        tracker.record_event("mcp:x", "AST_SLICE", 1000, 200,
                             measurement="measured", conversation_id="convA")
        tracker.record_event("mcp:x", "SCOPED_SEARCH", 5000, 0,
                             measurement="estimated", conversation_id="convA")
        with tracker._get_connection() as conn:
            conn.execute(
                "DELETE FROM events WHERE conversation_id = 'convA' AND event_type <> 'TURN_START'"
            )
        turn = tracker.get_turn_summary(root=self.tmp, session_id="mcp:x",
                                        conversation_id="convA")
        self.assertEqual(turn["session_measured_tokens"], 800)
        self.assertEqual(turn["session_estimated_tokens"], 5000)
        self.assertEqual(turn["session_saved_tokens"], 5800)


if __name__ == "__main__":
    unittest.main()
