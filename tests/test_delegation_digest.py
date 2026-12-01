"""Delegation: the child's rollout becomes a digest, its reads seed the cache.

The burn audit's largest leak was the orchestrator re-reading what the subagent
had just read (3.0M tokens). The digest is injected once, the read list is named,
and the content cache is seeded — but the bytes are never marked as delivered,
because the parent never received them; a pointer would be a lie.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.delegation as delegation
from tokensafe.agent_firewall import AgentFirewall
from tokensafe.metrics import MetricsTracker


def _child_transcript(path, read_paths):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = []
    for target in read_paths:
        lines.append(json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": target}}
            ]},
        }))
        lines.append(json.dumps({
            "type": "user",
            "message": {"content": [
                {"type": "tool_result", "content": "line\n" * 400}
            ]},
        }))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


class TestDelegationDigest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_delegation_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.tmp,
                                           "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.parent = os.path.join(self.tmp, "proj", "sess-1.jsonl")
        os.makedirs(os.path.dirname(self.parent), exist_ok=True)
        open(self.parent, "w", encoding="utf-8").close()
        self.read_file = os.path.join(self.tmp, "src", "app.py")
        os.makedirs(os.path.dirname(self.read_file), exist_ok=True)
        with open(self.read_file, "w", encoding="utf-8") as handle:
            handle.write("def main():\n    return 1\n")
        self.child = os.path.join(self.tmp, "proj", "sess-1", "subagents", "agent-1.jsonl")
        _child_transcript(self.child, [self.read_file])

    def test_agent_tool_names(self):
        for name in ("Task", "Agent", "subagent", "subagent_task", "task_run", "dispatch_agent"):
            self.assertTrue(delegation.is_agent_tool(name), name)
        for name in ("Read", "Bash", "", "tokensafe:apply_edits"):
            self.assertFalse(delegation.is_agent_tool(name), name)

    def test_the_child_transcript_is_found_from_the_parent_path(self):
        self.assertEqual(delegation.find_child_transcript(self.parent), self.child)
        self.assertIsNone(delegation.find_child_transcript(""))

    def test_read_files_are_extracted_from_the_rollout(self):
        files = delegation.extract_read_files(self.child)
        self.assertEqual(files, [self.read_file])

    def test_record_from_hook_writes_a_digest_and_seeds_the_cache(self):
        payload = {"conversationId": "sess-1", "transcriptPath": self.parent,
                   "toolCall": {"name": "Task", "args": {}}}
        digest = delegation.record_from_hook(payload)
        self.assertIsNotNone(digest)
        self.assertEqual(digest["files"], [self.read_file])
        self.assertTrue(os.path.exists(delegation.digest_path("sess-1")))

        tracker = MetricsTracker()
        hit, _text, _tokens = AgentFirewall.check_cache(
            "sess-1", self.read_file, symbol="", tracker=tracker, allow_pointer=False
        )
        self.assertTrue(hit)

    def test_a_non_agent_tool_is_ignored(self):
        payload = {"conversationId": "sess-1", "transcriptPath": self.parent,
                   "toolCall": {"name": "Read", "args": {}}}
        self.assertIsNone(delegation.record_from_hook(payload))
        self.assertFalse(os.path.exists(delegation.digest_path("sess-1")))

    def test_the_digest_is_injected_once_and_consumed(self):
        delegation.remember("sess-1", {"digest": "Child found the bug in app.py.", "files": [self.read_file]})
        first = delegation.take("sess-1")
        self.assertEqual(first["digest"], "Child found the bug in app.py.")
        self.assertIsNone(delegation.take("sess-1"))

    def test_render_names_the_files_and_forbids_the_reread(self):
        text = delegation.render({"digest": "Root cause: off-by-one.", "files": [self.read_file]})
        self.assertIn("Root cause: off-by-one.", text)
        self.assertIn("app.py", text)
        self.assertIn("do not re-read", text)

    def test_seeding_never_marks_the_bytes_as_delivered(self):
        import tokensafe.mcp_server as mcp
        before = dict(mcp._IN_PROCESS_DELIVERED)
        delegation.seed_cache("sess-1", [self.read_file])
        self.assertEqual(mcp._IN_PROCESS_DELIVERED, before)


if __name__ == "__main__":
    unittest.main()
