import os
import tempfile
import unittest

from tokensafe.metrics import MetricsTracker


class TestTurnFooterScope(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self.tracker = MetricsTracker(db_path=self.tmp.name)

    def tearDown(self):
        self.tracker.close()
        if os.path.exists(self.tmp.name):
            os.remove(self.tmp.name)

    def test_parent_root_other_session_is_not_summed(self):
        with tempfile.TemporaryDirectory() as parent:
            child = os.path.join(parent, "child")
            os.makedirs(child)
            self.tracker.record_event("convA", "TURN_START", 0, 0, {"root": parent})
            self.tracker.record_event(
                "convA", "TOOL_READ", 1000, 0, details={"target_file": "shot.png"}
            )
            self.tracker.record_event("mcp:x", "TOOL_CALL", 0, 0, {"tool": "scoped_search"})
            turn = self.tracker.get_turn_summary(root=child, session_id="mcp:x")
        self.assertTrue(turn["root_fallback"])
        self.assertEqual(turn["saved_tokens"], 0)
        self.assertEqual(turn["steps"], 1)
        self.assertIn("Session", turn["footer"])
        self.assertIn("Lifetime", turn["footer"])
        self.assertNotIn(" | T", turn["footer"])


if __name__ == "__main__":
    unittest.main()
