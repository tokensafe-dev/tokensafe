"""Tests for Trust Ring (U > T > A), SUPERSEDE lifecycle, and Hard-Literal Provenance."""

import os
import shutil
import tempfile
import unittest
from unittest import mock

from tokensafe.memory_guard import (
    can_mutate_ring,
    resolve_trust_ring,
    screen_entry,
    verify_literal_provenance,
)
from tokensafe.project_memory import ProjectMemory
from tokensafe.session_handoff import resume_card


class MemoryTrustSupersedeTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ts_trust_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="ts_trust_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        env.start()
        self.addCleanup(env.stop)
        self.mem = ProjectMemory(self.ws)

    def test_trust_ring_resolution_and_authority(self):
        self.assertEqual(resolve_trust_ring("user", "auto_stop"), "U")
        self.assertEqual(resolve_trust_ring("agent", "manual"), "U")
        self.assertEqual(resolve_trust_ring("tool", "tool"), "T")
        self.assertEqual(resolve_trust_ring("agent", "subagent"), "T")
        self.assertEqual(resolve_trust_ring("agent", "auto_stop"), "A")
        self.assertTrue(can_mutate_ring("U", "U"))
        self.assertTrue(can_mutate_ring("U", "T"))
        self.assertTrue(can_mutate_ring("U", "A"))
        self.assertTrue(can_mutate_ring("T", "A"))
        self.assertFalse(can_mutate_ring("T", "U"))
        self.assertFalse(can_mutate_ring("A", "U"))
        self.assertFalse(can_mutate_ring("A", "T"))

    def test_lower_ring_cannot_supersede_user_rule(self):
        u_entry = self.mem.remember(
            "decision", "Always bind staging server to port 7443",
            author="user", source="manual", topic="staging-port",
        )
        self.assertEqual(u_entry["trust_ring"], "U")

        blocked_t = self.mem.remember(
            "decision", "Switch staging server to port 9999",
            author="tool", source="tool", supersedes=u_entry["id"],
        )
        self.assertTrue(blocked_t.get("blocked_by_trust_ring"))
        self.assertEqual(blocked_t["actor_ring"], "T")
        self.assertEqual(blocked_t["target_ring"], "U")

        blocked_a = self.mem.remember(
            "decision", "Use staging port 8888 instead of 7443",
            author="agent", source="auto_stop", topic="staging-port",
        )
        self.assertTrue(blocked_a.get("blocked_by_trust_ring"))
        self.assertEqual(blocked_a["actor_ring"], "A")

        # Original U rule must still be active and unchanged.
        active = self.mem.visible_entries("decisions")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], u_entry["id"])
        self.assertEqual(self.mem.load()["stats"]["trust_blocked"], 2)
        self.assertEqual(len(self.mem.pending()), 2)

    def test_user_supersede_lifecycle(self):
        old_entry = self.mem.remember(
            "decision", "Staging environment uses port 8080 for API",
            author="user", source="manual", topic="staging-port",
        )
        new_entry = self.mem.remember(
            "decision", "Staging environment uses port 7443 for API",
            author="user", source="manual", supersedes=old_entry["id"],
        )
        self.assertEqual(new_entry["supersedes"], old_entry["id"])

        visible = self.mem.visible_entries("decisions")
        self.assertEqual([e["id"] for e in visible], [new_entry["id"]])

        all_entries = self.mem.visible_entries("decisions", include_superseded=True)
        old_after = next(e for e in all_entries if e["id"] == old_entry["id"])
        self.assertEqual(old_after["status"], "superseded")
        self.assertEqual(old_after["superseded_by"], new_entry["id"])

        recalled = self.mem.recall("staging port", limit=5)
        self.assertEqual([e["id"] for e in recalled["decisions"]], [new_entry["id"]])

        recalled_all = self.mem.recall("staging port", limit=5, include_superseded=True)
        self.assertEqual(len(recalled_all["decisions"]), 2)

    def test_dedup_never_downgrades_trust_ring(self):
        u_entry = self.mem.remember(
            "decision", "Never commit credentials or local env secrets",
            author="user", source="manual",
        )
        again = self.mem.remember(
            "decision", "Never commit credentials or local env secrets",
            author="agent", source="auto_stop",
        )
        self.assertEqual(again["id"], u_entry["id"])
        self.assertEqual(again["trust_ring"], "U")

    def test_resume_card_separates_u_from_ta(self):
        self.mem.remember(
            "decision", "Agent inferred caching retry window is 15 seconds",
            author="agent", source="auto_stop",
        )
        card_no_u = resume_card(self.ws, max_chars=900)
        self.assertNotIn("Standing decisions:", card_no_u)
        self.assertIn("Reference notes [T/A]:", card_no_u)

        self.mem.remember(
            "decision", "Always run pytest before merging backend changes",
            author="user", source="manual",
        )
        card_both = resume_card(self.ws, max_chars=900)
        self.assertIn("Standing decisions: Always run pytest", card_both)
        self.assertIn("Reference notes [T/A]: Agent inferred caching", card_both)

    def test_hard_literal_provenance_check(self):
        sources = [
            "Server runs on :8080 inside tokensafe/server.py (version 1.2.3). "
            "In 2026 we saw error -32001 from OCC checks."
        ]
        ok_res = verify_literal_provenance(
            "Keep server.py on :8080 at v1.2.3, handle -32001, review in 2028",
            sources,
        )
        self.assertTrue(ok_res["ok"], ok_res)

        bad_res = verify_literal_provenance(
            "Move src/fake_mod.py to port 7443 and handle -32999 by 2040",
            sources,
        )
        self.assertFalse(bad_res["ok"])
        joined = " ".join(bad_res["ungrounded"])
        self.assertIn("port:7443", joined)
        self.assertIn("path:src/fake_mod.py", joined)
        self.assertIn("error:-32999", joined)
        self.assertIn("year:2040", joined)

        verdict = screen_entry(
            "Switch staging server to port 7443",
            source="auto_stop",
            author="agent",
            source_texts=sources,
        )
        self.assertTrue(verdict["suspect"])
        self.assertTrue(any(r["kind"] == "ungrounded_literal" for r in verdict["reasons"]))


if __name__ == "__main__":
    unittest.main()
