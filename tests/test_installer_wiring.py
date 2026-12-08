"""wiring_notice is one-shot per conversation and install clears it."""

import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.adapter_core import record_turn_start
from tokensafe.installer import AgentInstaller
from tokensafe.metrics import MetricsTracker


class WiringNoticeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_wiring_")
        self.data = os.path.join(self.tmp, "data")
        self.db = os.path.join(self.tmp, "metrics.db")
        os.makedirs(self.data, exist_ok=True)
        self.env = patch.dict(os.environ, {
            "HOME": self.tmp,
            "TOKENSAFE_DATA_DIR": self.data,
            "TOKENSAFE_DB_PATH": self.db,
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _tracker(self):
        return MetricsTracker(db_path=self.db)

    def test_notice_is_shown_once_per_conversation(self):
        AgentInstaller._write_wiring_state(notice="TokenSafe 5.10.12 repaired; restart")
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="antigravity", prompt_hash="a")
        first = tracker.get_turn_summary(root=self.tmp, session_id="mcp:x", conversation_id="convA")
        second = tracker.get_turn_summary(root=self.tmp, session_id="mcp:x", conversation_id="convA")
        self.assertIn("repaired", first["wiring_notice"] or "")
        self.assertIsNone(second["wiring_notice"])
        other = tracker.get_turn_summary(root=self.tmp, session_id="mcp:x", conversation_id="convB")
        self.assertIsNotNone(other["wiring_notice"])

    def test_install_clears_a_stale_notice(self):
        AgentInstaller._write_wiring_state(notice="old repair")
        AgentInstaller._write_wiring_state(clear_notice=True)
        state = AgentInstaller._read_wiring_state()
        self.assertNotIn("notice", state)


if __name__ == "__main__":
    unittest.main()
