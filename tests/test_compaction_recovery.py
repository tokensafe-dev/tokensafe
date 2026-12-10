"""Tests for transcript recall and post-compaction recovery."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from tokensafe import compaction_recovery as recovery
from tokensafe import transcript_recall as recall
from tokensafe.project_memory import ProjectMemory


def _write_jsonl(path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")


def _claude_transcript(path, cwd="/tmp/proj"):
    records = [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-12-01T10:00:00Z",
            "cwd": cwd,
            "message": {"role": "user", "content": [{"type": "text", "text": "Fix the login bug in orders.py"}]},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": "2026-12-01T10:01:00Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "I decided to use JWT instead of sessions because the API is stateless."}],
            },
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "timestamp": "2026-12-01T10:02:00Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Traceback: database error when reading orders"}],
            },
        },
        {
            "type": "user",
            "uuid": "u2",
            "timestamp": "2026-12-01T10:03:00Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "Next step: add a regression test for the token refresh path"}]},
        },
        {
            "type": "assistant",
            "uuid": "a3",
            "timestamp": "2026-12-01T10:04:00Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "orders.py"}}],
            },
        },
        {
            "type": "system",
            "subtype": "compact_boundary",
            "compactMetadata": {"preservedMessages": {"allUuids": ["a3"]}},
            "timestamp": "2026-12-01T10:05:00Z",
        },
    ]
    _write_jsonl(path, records)


class TestTranscriptRecall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = os.path.join(self.tmp.name, "data")
        self.env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data_dir})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = os.path.join(self.tmp.name, "session-abc.jsonl")
        _claude_transcript(self.path)

    def test_iter_turns_normalizes_claude_messages_and_tools(self):
        turns = list(recall.iter_turns(self.path, "claude"))
        self.assertEqual(len(turns), 5)
        self.assertEqual(turns[0].role, "user")
        self.assertIn("login bug", turns[0].text)
        self.assertIn("Read(orders.py)", turns[4].tool_text)

    def test_search_ranks_error_and_decisions(self):
        result = recall.search("database error", transcript_path=self.path, scope="all")
        self.assertTrue(result["results"])
        self.assertIn("database error", result["results"][0]["snippet"])
        self.assertIn("[TS recall]", result["text"])

    def test_search_filters_by_since_and_until(self):
        result = recall.search(
            "login", transcript_path=self.path, scope="all",
            since="2026-12-01T10:02:00Z", until="2026-12-01T10:04:00Z",
        )
        self.assertTrue(all(r["ts"] >= "2026-12-01T10:02:00Z" for r in result["results"]))

    def test_drill_down_returns_the_full_turn(self):
        result = recall.search("database error", transcript_path=self.path, scope="all")
        turn_id = result["results"][0]["id"]
        full = recall.drill_down(turn_id, scope="all", transcript_path=self.path)
        self.assertTrue(full["ok"])
        self.assertIn("database error", full["text"])

    def test_remember_and_lookup_session(self):
        recall.remember_session("s1", self.path, agent="claude", cwd="/tmp/proj")
        info = recall.lookup_session("s1")
        self.assertEqual(info["path"], self.path)


class TestCompactionRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.tmp.name, "data")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.path = os.path.join(self.tmp.name, "session-abc.jsonl")
        _claude_transcript(self.path)

    def test_marker_is_one_shot_and_ttl_bounded(self):
        recovery.mark_pending("s1", self.path, agent="claude", reason="test")
        self.assertIsNotNone(recovery.read_pending("s1"))
        first = recovery.take_pending("s1")
        self.assertEqual(first["transcript_path"], self.path)
        self.assertIsNone(recovery.take_pending("s1"))

        recovery.mark_pending("s2", self.path)
        marker = recovery._marker_path("s2")
        with open(marker, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        payload["pending_since_ms"] = int((time.time() - 3600) * 1000)
        with open(marker, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        self.assertIsNone(recovery.read_pending("s2"))
        self.assertFalse(os.path.exists(marker))

    def test_digest_ranks_dropped_turns_and_preserves_orientation(self):
        digest = recovery.build_digest(self.path, "claude")
        self.assertIsNotNone(digest)
        self.assertIn("[TokenSafe Post-Compaction Restore]", digest)
        self.assertIn("Card for the next prompt", digest)
        self.assertIn("Goal:", digest)
        self.assertIn("login bug", digest)
        self.assertIn("id session-abc:", digest)
        self.assertLessEqual(len(digest), recovery.DEFAULT_MAX_CHARS)
        # The preserved turn is not offered as a dropped pointer.
        self.assertNotIn("#4]", digest)

    def test_consume_digest_clears_marker(self):
        recovery.mark_pending("s3", self.path, agent="claude")
        digest = recovery.consume_digest("s3", self.path, "claude")
        self.assertTrue(digest)
        self.assertIsNone(recovery.read_pending("s3"))

    def test_sweep_stale_markers(self):
        recovery.mark_pending("s4", self.path)
        marker = recovery._marker_path("s4")
        with open(marker, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        payload["pending_since_ms"] = int((time.time() - 7200) * 1000)
        with open(marker, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        self.assertGreaterEqual(recovery.sweep_stale(), 1)


# ---------------------------------------------------------------------------
# Restore card: the small (<= 800 chars) digest every hook injects
# ---------------------------------------------------------------------------


def _pointer_lines(digest):
    return [line for line in digest.splitlines() if line.startswith("- [")]


class TestRestoreCard(unittest.TestCase):
    """Each test runs in its own temp data dir + HOME; nothing escapes tmp."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = os.path.join(self.tmp.name, "data")
        self.home = os.path.join(self.tmp.name, "home")
        self.ws = os.path.join(self.tmp.name, "ws")
        for path in (self.data_dir, self.home, self.ws):
            os.makedirs(path)
        self.env = mock.patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.data_dir,
                "HOME": self.home,
                "USERPROFILE": self.home,
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_card_from_compacted_transcript_is_small_and_named(self):
        path = os.path.join(self.tmp.name, "session-card.jsonl")
        _claude_transcript(path, cwd=self.ws)

        digest = recovery.build_digest(path, "claude", budget="card")
        self.assertIsNotNone(digest)
        self.assertEqual(digest.splitlines()[0], "[TokenSafe Post-Compaction Restore]")
        self.assertIn("Card for the next prompt", digest)
        self.assertIn("Goal:", digest)
        # Dropped turns become pointers, capped for the card.
        pointers = _pointer_lines(digest)
        self.assertGreaterEqual(len(pointers), 1)
        self.assertLessEqual(len(pointers), recovery.CARD_MAX_POINTERS)
        self.assertIn("login bug", digest)
        self.assertLessEqual(len(digest), recovery.CARD_MAX_CHARS)
        self.assertLessEqual(recovery.CARD_MAX_CHARS, 800)

    def test_card_carries_project_decisions_and_run_command(self):
        path = os.path.join(self.tmp.name, "session-memory.jsonl")
        _claude_transcript(path, cwd=self.ws)

        memory = ProjectMemory(self.ws)
        memory.remember(
            "decision", "Keep JWT refresh tokens for the login path", files=["orders.py"]
        )
        memory.remember("decision", "Use one response cache for the login refresh path")
        stale_auto = memory.remember(
            "decision", "Old auto decision about login refresh path", source="auto_stop"
        )
        # Age the auto_stop entry past the 30-day staleness window.
        with open(memory.path, "r", encoding="utf-8") as fh:
            stored = json.load(fh)
        for entry in stored["decisions"]:
            if entry.get("id") == stale_auto["id"]:
                entry["ts"] = time.time() - 40 * 86400
        with open(memory.path, "w", encoding="utf-8") as fh:
            json.dump(stored, fh)
        memory.record_command("python3 -m pytest -q", exit_code=0)

        recovery.mark_pending("session-memory", path, agent="claude", cwd=self.ws)
        digest = recovery.consume_digest("session-memory", path, "claude")

        self.assertIsNotNone(digest)
        self.assertIn("- Keep JWT refresh tokens for the login path (files: orders.py)", digest)
        self.assertIn("- Use one response cache for the login refresh path", digest)
        self.assertNotIn("Old auto decision", digest)  # stale and auto_stop
        self.assertIn("Run: python3 -m pytest -q", digest)
        self.assertLessEqual(len(digest), recovery.CARD_MAX_CHARS)

        # The event records how much of the card was decisions, plus a token estimate.
        from tokensafe.metrics import MetricsTracker

        event = MetricsTracker().get_last_event("session-memory", "COMPACTION_RECOVERY")
        self.assertIsNotNone(event)
        details = event.get("details") or {}
        if isinstance(details, str):
            details = json.loads(details)
        self.assertEqual(details.get("decisions"), 2)
        self.assertEqual(details.get("tokens_est"), len(digest) // 4)

    def test_consume_digest_is_one_shot_for_the_card(self):
        path = os.path.join(self.tmp.name, "session-once.jsonl")
        _claude_transcript(path)
        recovery.mark_pending("card-once", path, agent="claude")
        first = recovery.consume_digest("card-once", path, "claude")
        self.assertTrue(first)
        self.assertIsNone(recovery.consume_digest("card-once", path, "claude"))

    def test_no_boundary_and_no_orientation_returns_none(self):
        path = os.path.join(self.tmp.name, "session-plain.jsonl")
        _write_jsonl(path, [
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "working on it"}],
                },
            }
        ])
        with mock.patch.object(recovery, "_orientation", return_value={}):
            self.assertIsNone(recovery.build_digest(path, "claude", budget="card"))


if __name__ == "__main__":
    unittest.main()
