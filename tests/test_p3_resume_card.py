"""P3: session resume card, standing directives, one-shot per session."""

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from tokensafe.project_memory import ProjectMemory
from tokensafe.session_handoff import (
    extract_and_save,
    resume_card,
    resume_card_for_session,
)


def _records(cwd):
    return [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-12-03T10:00:00Z",
            "cwd": cwd,
            "message": {"role": "user", "content": [{"type": "text", "text": "Fix JWT refresh race in auth_service.py"}]},
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "timestamp": "2026-12-03T10:02:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": os.path.join(cwd, "auth_service.py")}},
                    {"type": "text", "text": "I decided to serialize refresh token rotation with a per-user lock."},
                ],
            },
        },
        {
            "type": "assistant",
            "uuid": "a3",
            "timestamp": "2026-12-03T10:03:00Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Remaining follow-up: add an integration test for concurrent refresh requests."}],
            },
        },
    ]


class ResumeCardTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ts_resume_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="ts_resume_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        env.start()
        self.addCleanup(env.stop)
        self.auth = os.path.join(self.ws, "auth_service.py")
        with open(self.auth, "w", encoding="utf-8") as fh:
            fh.write("def refresh():\n    return True\n")
        with open(os.path.join(self.ws, "package.json"), "w", encoding="utf-8") as fh:
            fh.write('{"dependencies": {"react": "^18.0.0"}}')

    def _handoff(self, sid="sess-prev"):
        tp = os.path.join(self.data, f"{sid}.jsonl")
        with open(tp, "w", encoding="utf-8") as fh:
            for rec in _records(self.ws):
                fh.write(json.dumps(rec) + "\n")
        extract_and_save(sid, tp, agent="claude_code", cwd=self.ws)

    def test_new_project_stays_silent(self):
        self.assertEqual(resume_card(self.ws), "")

    def test_card_carries_goal_files_directives_todos_and_budget(self):
        self._handoff()
        ProjectMemory(self.ws).remember(
            "decision",
            "Never rewrite the auth module without the lock table in place",
            author="user",
        )
        card = resume_card(self.ws, max_chars=900)
        self.assertIn("[TokenSafe Resume Card]", card)
        self.assertIn("Goal: Fix JWT refresh", card)
        self.assertIn("Files edited: auth_service.py", card)
        self.assertIn("Standing decisions:", card)
        self.assertIn("lock table", card)
        self.assertIn("Open TODO:", card)
        self.assertLessEqual(len(card), 900)

    def test_card_is_capped(self):
        self._handoff()
        card = resume_card(self.ws, max_chars=120)
        self.assertLessEqual(len(card), 120)

    def test_session_card_is_one_shot_and_skips_compaction(self):
        self._handoff()
        self.assertEqual(
            resume_card_for_session("new-1", self.ws, source="compact"), ""
        )
        first = resume_card_for_session("new-1", self.ws, source="startup")
        self.assertIn("[TokenSafe Resume Card]", first)
        self.assertEqual(resume_card_for_session("new-1", self.ws, source="startup"), "")
        # A different session still gets its own card.
        self.assertIn("[TokenSafe Resume Card]", resume_card_for_session("new-2", self.ws, source="resume"))

    def test_claude_session_start_injects_the_card(self):
        from hooks import claude_code_hook

        self._handoff()
        res = claude_code_hook.handle(
            "SessionStart",
            {
                "session_id": "hook-new-1",
                "transcript_path": os.path.join(self.data, "hook-new-1.jsonl"),
                "cwd": self.ws,
                "source": "startup",
            },
        )
        ctx = (res.get("hookSpecificOutput") or {}).get("additionalContext") or ""
        self.assertIn("[TokenSafe Resume Card]", ctx)


if __name__ == "__main__":
    unittest.main()
