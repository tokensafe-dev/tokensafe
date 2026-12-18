"""Shared Context Bus step 1: per-project fact stream + session_context wiring."""

import json
import os
import sys
import tempfile
import time
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import context_bus  # noqa: E402
from tokensafe.mcp import context_tools  # noqa: E402


class _BusCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = os.path.join(self.tmp.name, "data")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.ws, exist_ok=True)
        self._old = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self.data
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._old


class TestContextBusPrimitives(_BusCase):
    def test_publish_and_recent_newest_first(self):
        context_bus.publish(self.ws, "first fact", kind="note", author="agent", session_id="s1", now=1000)
        context_bus.publish(self.ws, "second fact", kind="decision", author="user", session_id="s2", now=1001)
        entries = context_bus.recent(self.ws, now=1002)
        self.assertEqual([e["text"] for e in entries], ["second fact", "first fact"])
        self.assertEqual(entries[0]["kind"], "decision")
        self.assertEqual(entries[0]["author"], "user")

    def test_bus_lives_outside_the_workspace(self):
        context_bus.publish(self.ws, "fact", now=1000)
        path = context_bus.bus_path(self.ws)
        self.assertTrue(path.startswith(self.data))
        self.assertFalse(any(f.endswith("context_bus.jsonl") for _, _, fs in os.walk(self.ws) for f in fs))

    def test_empty_text_stores_nothing(self):
        self.assertIsNone(context_bus.publish(self.ws, "   "))
        self.assertEqual(context_bus.recent(self.ws), [])

    def test_text_is_bounded_and_unknown_kind_falls_back(self):
        entry = context_bus.publish(self.ws, "x" * 900, kind="bogus", now=1000)
        self.assertEqual(entry["kind"], "note")
        self.assertLessEqual(len(entry["text"]), context_bus.MAX_TEXT_CHARS)
        self.assertTrue(entry["text"].endswith("…"))

    def test_files_capped(self):
        entry = context_bus.publish(self.ws, "many files", files=[f"f{i}.py" for i in range(30)], now=1000)
        self.assertEqual(len(entry["files"]), context_bus.MAX_FILES)

    def test_expired_entries_are_dropped(self):
        base = time.time()
        context_bus.publish(self.ws, "stale", ttl_seconds=60, now=base)
        context_bus.publish(self.ws, "fresh", ttl_seconds=60, now=base + 50)
        self.assertEqual([e["text"] for e in context_bus.recent(self.ws, now=base + 100)], ["fresh"])
        # pruning persists on the next write
        context_bus.publish(self.ws, "third", ttl_seconds=600, now=base + 105)
        raw = open(context_bus.bus_path(self.ws), encoding="utf-8").read().strip().splitlines()
        self.assertEqual(len(raw), 2)

    def test_query_and_exclude_session(self):
        context_bus.publish(self.ws, "endpoint /api/orders verified", session_id="other", now=1000)
        context_bus.publish(self.ws, "endpoint /api/cart verified", session_id="me", now=1001)
        hit = context_bus.recent(self.ws, query="orders", now=1002)
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["session_id"], "other")
        others = context_bus.recent(self.ws, exclude_session="me", now=1002)
        self.assertEqual([e["text"] for e in others], ["endpoint /api/orders verified"])

    def test_entry_cap_keeps_newest(self):
        base = time.time()
        for i in range(context_bus.MAX_ENTRIES + 5):
            context_bus.publish(self.ws, f"fact {i}", now=base + i)
        entries = context_bus.recent(self.ws, limit=context_bus.MAX_ENTRIES + 50, now=base + 9999)
        self.assertEqual(len(entries), context_bus.MAX_ENTRIES)
        self.assertEqual(entries[0]["text"], f"fact {context_bus.MAX_ENTRIES + 4}")

    def test_digest_lines(self):
        context_bus.publish(self.ws, "changed auth", kind="change", author="agent", files=["auth.py"], now=1000)
        text = context_bus.digest(self.ws, now=1001)
        self.assertIn("- [change] agent: changed auth (auth.py)", text)
        self.assertEqual(context_bus.digest(self.ws, now=99999), "")

    def test_corrupt_lines_are_skipped(self):
        path = context_bus.bus_path(self.ws)
        context_bus.publish(self.ws, "ok", now=1000)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("{not json\n")
        self.assertEqual([e["text"] for e in context_bus.recent(self.ws, now=1001)], ["ok"])


class TestSessionContextWiring(_BusCase):
    def _call(self, action, **args):
        args.setdefault("workspace_dir", self.ws)
        args.setdefault("action", action)
        res = context_tools._project_memory_action(action, args)
        return json.loads(res["content"][0]["text"])

    def test_remember_publishes_to_bus_and_recall_reads_it_back(self):
        out = self._call("remember", kind="decision", text="Use UTC timestamps everywhere", author="user")
        self.assertTrue(out.get("ok"))
        self.assertTrue(out.get("shared"))
        entries = context_bus.recent(self.ws)
        self.assertEqual(len(entries), 1)
        self.assertIn("UTC timestamps", entries[0]["text"])
        self.assertEqual(entries[0]["kind"], "decision")

        # recall skips this session's own entries; a sibling session's fact is returned
        context_bus.publish(self.ws, "UTC is also the wire format", kind="note", session_id="sibling")
        recalled = self._call("recall", query="UTC")
        self.assertTrue(recalled.get("ok"))
        self.assertEqual([e["text"] for e in recalled.get("shared") or []], ["UTC is also the wire format"])


if __name__ == "__main__":
    unittest.main()
