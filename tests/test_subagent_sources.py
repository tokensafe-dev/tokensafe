"""Subagent sources: ZCode session DB, rollout files, normalizer, hook wiring."""

import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import tokensafe.delegation as delegation
from tokensafe.agent_firewall import AgentFirewall
from tokensafe import subagent_sources as sources


def _make_zcode_db(path, parent_id="sess_main-1", child_id="sess_subagent_agent-1",
                   link_only=False, child_updated_ms=None):
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, time_updated INTEGER);
        CREATE TABLE session_task_link (id TEXT PRIMARY KEY, parent_session_id TEXT,
            child_session_id TEXT, time_updated INTEGER);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, sequence INTEGER,
            time_created INTEGER, time_updated INTEGER, data TEXT);
        CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
            sequence INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);
        """
    )
    now_ms = int(child_updated_ms if child_updated_ms is not None else time.time() * 1000)
    con.execute("INSERT INTO session VALUES (?,?,?)", (parent_id, None, now_ms))
    con.execute(
        "INSERT INTO session VALUES (?,?,?)",
        (child_id, None if link_only else parent_id, now_ms),
    )
    if link_only:
        con.execute(
            "INSERT INTO session_task_link VALUES (?,?,?,?)",
            ("link-1", parent_id, child_id, now_ms),
        )
    return con, now_ms


def _add_zcode_message(con, child_id, idx, role, parts):
    mid = f"msg-{idx}"
    con.execute(
        "INSERT INTO message VALUES (?,?,?,?,?,?)",
        (mid, child_id, idx, idx, idx, json.dumps({"role": role})),
    )
    for pidx, part in enumerate(parts):
        con.execute(
            "INSERT INTO part VALUES (?,?,?,?,?,?,?)",
            (f"part-{idx}-{pidx}", mid, child_id, pidx, idx, idx, json.dumps(part)),
        )


class TestSubagentSources(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_subagent_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.tmp,
            "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
            "TOKENSAFE_ZCODE_DB": os.path.join(self.tmp, "no-such-zcode.sqlite"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.read_file = os.path.join(self.tmp, "src", "app.py")
        os.makedirs(os.path.dirname(self.read_file), exist_ok=True)
        with open(self.read_file, "w", encoding="utf-8") as handle:
            handle.write("def main():\n    return 1\n")

    def _zcode_db(self, **kwargs):
        path = os.path.join(self.tmp, "zcode.sqlite")
        con, now_ms = _make_zcode_db(path, **kwargs)
        _add_zcode_message(con, kwargs.get("child_id", "sess_subagent_agent-1"), 0, "user", [
            {"type": "text", "text": "explore the callers", "synthetic": True},
        ])
        _add_zcode_message(con, kwargs.get("child_id", "sess_subagent_agent-1"), 1, "assistant", [
            {"type": "tool", "tool": "Read", "state": {"status": "completed",
                                                       "input": {"file_path": self.read_file}}},
        ])
        _add_zcode_message(con, kwargs.get("child_id", "sess_subagent_agent-1"), 2, "assistant", [
            {"type": "text", "text": "Found 3 callers in src/app.py"},
            {"type": "step-start"},
        ])
        con.commit()
        con.close()
        os.environ["TOKENSAFE_ZCODE_DB"] = path
        return now_ms

    def test_zcode_db_child_digest_and_cache_seed(self):
        self._zcode_db()
        payload = {"conversationId": "sess_main-1", "toolCall": {"name": "Agent"}}
        digest = delegation.record_from_hook(payload, agent="zcode")
        self.assertIsNotNone(digest)
        self.assertIn("Found 3 callers", digest["digest"])
        self.assertEqual(digest["files"], [os.path.abspath(self.read_file)])
        self.assertEqual(digest["child"], "sess_subagent_agent-1")
        self.assertTrue(os.path.isfile(delegation.digest_path("sess_main-1")))
        taken = delegation.take("sess_main-1")
        self.assertEqual(taken["digest"], digest["digest"])
        self.assertIsNone(delegation.take("sess_main-1"))  # one-shot
        hit, _text, _tokens = AgentFirewall.check_cache(
            "sess_main-1", self.read_file, symbol="", allow_pointer=False
        )
        self.assertTrue(hit)

    def test_zcode_parent_id_without_prefix_matches(self):
        self._zcode_db()
        payload = {"session_id": "main-1", "tool_name": "Task"}
        digest = delegation.record_from_hook(payload, agent="zcode")
        self.assertIsNotNone(digest)
        self.assertTrue(digest["files"])

    def test_zcode_session_task_link_only(self):
        self._zcode_db(link_only=True)
        found = sources.zcode_child_records("sess_main-1")
        self.assertIsNotNone(found)
        self.assertTrue(found["records"])

    def test_zcode_stale_child_ignored(self):
        old = (time.time() - 3600) * 1000
        self._zcode_db(child_updated_ms=old)
        payload = {"conversationId": "sess_main-1", "toolCall": {"name": "Agent"}}
        self.assertIsNone(delegation.record_from_hook(payload, agent="zcode"))

    def test_zcode_missing_or_corrupt_db_fails_open(self):
        payload = {"conversationId": "sess_main-1", "toolCall": {"name": "Agent"}}
        self.assertIsNone(delegation.record_from_hook(payload, agent="zcode"))
        broken = os.path.join(self.tmp, "broken.sqlite")
        with open(broken, "w", encoding="utf-8") as handle:
            handle.write("not a database")
        os.environ["TOKENSAFE_ZCODE_DB"] = broken
        self.assertIsNone(delegation.record_from_hook(payload, agent="zcode"))

    def test_normalizer_shapes_and_read_files(self):
        records = [
            {"type": "tool", "tool": "Read", "state": {"input": {"file_path": "/a/one.py"}}},
            {"tool_name": "read_file", "tool_input": {"path": "/b/two.py"}},
            {"message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/c/three.py"}},
                {"type": "text", "text": "answer text"},
            ]}},
        ]
        files = delegation.extract_read_files_from_records(records)
        self.assertEqual(files, ["/a/one.py", "/b/two.py", "/c/three.py"])
        digest = delegation.build_digest_from_records(records, "label")
        self.assertIn("answer text", digest["digest"])
        self.assertEqual(digest["child"], "label")

    def test_kimi_hook_wires_delegation(self):
        from hooks.kimi_hook import handle as kimi_handle

        parent = os.path.join(self.tmp, "proj", "sess-k.jsonl")
        os.makedirs(os.path.dirname(parent), exist_ok=True)
        open(parent, "w", encoding="utf-8").close()
        child = os.path.join(self.tmp, "proj", "sess-k", "subagents", "agent-1.jsonl")
        os.makedirs(os.path.dirname(child), exist_ok=True)
        with open(child, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": self.read_file}},
                {"type": "text", "text": "kimi child done"},
            ]}}) + "\n")
        payload = {"session_id": "sess-k", "transcript_path": parent, "tool_name": "Agent"}
        kimi_handle("PostToolUse", payload)
        self.assertTrue(os.path.isfile(delegation.digest_path("sess-k")))
        self.assertIn("kimi child done", delegation.take("sess-k")["digest"])

    def test_cursor_hook_wires_delegation(self):
        from hooks.cursor_hook import handle as cursor_handle

        parent = os.path.join(self.tmp, "proj", "sess-c.jsonl")
        os.makedirs(os.path.dirname(parent), exist_ok=True)
        open(parent, "w", encoding="utf-8").close()
        child = os.path.join(self.tmp, "proj", "sess-c", "subagents", "agent-1.jsonl")
        os.makedirs(os.path.dirname(child), exist_ok=True)
        with open(child, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"message": {"role": "assistant", "content": [
                {"type": "text", "text": "cursor child done"},
            ]}}) + "\n")
        payload = {"conversation_id": "sess-c", "transcript_path": parent,
                   "tool_name": "Task", "cwd": self.tmp}
        cursor_handle("postToolUse", payload)
        self.assertTrue(os.path.isfile(delegation.digest_path("sess-c")))
        self.assertIn("cursor child done", delegation.take("sess-c")["digest"])


if __name__ == "__main__":
    unittest.main()
