"""Tests for pure-stdlib BM25F ranker, MMR-lite diversification, anti-crowding, and Zero-Inject Gate."""

import os
import shutil
import tempfile
import unittest
from unittest import mock

from tokensafe.memory_ranker import (
    apply_anti_crowding,
    bm25f_score,
    diversify_greedy,
    tokenize_query,
)
from tokensafe.project_memory import ProjectMemory


class MemoryRankerGateTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ts_rank_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="ts_rank_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        env.start()
        self.addCleanup(env.stop)
        self.mem = ProjectMemory(self.ws)

    def test_bm25f_prefers_topic_and_file_matches(self):
        docs = [
            {"topic": "", "files": [], "text": "Mentioned auth once in passing", "why": ""},
            {"topic": "auth-jwt", "files": ["src/auth.py"], "text": "JWT token rotation policy", "why": "security"},
            {"topic": "billing", "files": ["src/billing.py"], "text": "Stripe invoice webhook retry", "why": ""},
        ]
        scores = bm25f_score(tokenize_query("auth jwt src/auth.py"), docs)
        self.assertGreater(scores[1], scores[0])
        self.assertEqual(scores[2], 0.0)

    def test_zero_inject_gate_tiny_and_unrelated(self):
        self.mem.remember(
            "decision", "Use PostgreSQL 16 on port 5432 for staging migrations",
            files=["db/migrate.py"], topic="staging-db", author="user",
        )
        # Single-entry exact match must still clear tau_gate=1.2.
        hit = self.mem.recall("staging migrations postgresql 5432", limit=5)
        self.assertFalse(hit["zero_inject"])
        self.assertEqual(len(hit["decisions"]), 1)

        # Unrelated query must return zero-inject silence.
        miss = self.mem.recall("quantum entanglement photon polarization", limit=5)
        self.assertTrue(miss["zero_inject"])
        self.assertEqual(miss["decisions"], [])
        self.assertEqual(miss["notes"], [])
        self.assertEqual(miss["gate_score"], 0.0)

    def test_mmr_diversify_spreads_across_groups(self):
        items = [
            (3.0, {"id": "a1", "group": "auth.py", "text": "auth jwt lock rotation table"}),
            (2.9, {"id": "a2", "group": "auth.py", "text": "auth jwt lock rotation policy"}),
            (2.8, {"id": "a3", "group": "auth.py", "text": "auth jwt lock rotation cache"}),
            (2.4, {"id": "b1", "group": "billing.py", "text": "billing stripe invoice rotation"}),
            (2.2, {"id": "c1", "group": "proxy.py", "text": "proxy upstream timeout retry"}),
        ]
        selected = diversify_greedy(
            items,
            limit=4,
            group_fn=lambda x: x["group"],
            tokens_fn=lambda x: set(tokenize_query(x["text"])),
            max_per_group=2,
        )
        groups = [x["group"] for _, x in selected]
        self.assertLessEqual(groups.count("auth.py"), 2)
        self.assertIn("billing.py", groups)
        self.assertIn("proxy.py", groups)

    def test_anti_crowding_caps_a_ring(self):
        items = [
            {"id": "a1", "ring": "A"},
            {"id": "a2", "ring": "A"},
            {"id": "a3", "ring": "A"},
            {"id": "a4", "ring": "A"},
            {"id": "u1", "ring": "U"},
            {"id": "t1", "ring": "T"},
            {"id": "u2", "ring": "U"},
            {"id": "t2", "ring": "T"},
            {"id": "u3", "ring": "U"},
        ]
        selected = apply_anti_crowding(items, limit=6, ring_fn=lambda x: x["ring"])
        a_count = sum(1 for x in selected if x["ring"] == "A")
        self.assertEqual(len(selected), 6)
        self.assertLessEqual(a_count, 2)  # max(1, 6 // 3) == 2


if __name__ == "__main__":
    unittest.main()
