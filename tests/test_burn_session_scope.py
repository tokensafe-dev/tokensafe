"""Regression: the Live Burn Guard must measure only the current session.

A brand-new Claude Code session got "Session context is 321,817 tokens ...
start a fresh session" at SessionStart: the fresh session's transcript did not
exist yet, so the monitor fell back to the newest *.jsonl in
~/.claude/projects (another, large session) and warned about it.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.burn_monitor import collect_live_burn_snapshot, get_burn_warnings


def _write_big_transcript(path: str, input_tokens: int = 321817) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for i in range(3):
            f.write(json.dumps({
                "timestamp": f"2026-12-01T10:00:0{i}Z",
                "message": {
                    "model": "claude-opus",
                    "usage": {
                        "input_tokens": 10,
                        "cache_read_input_tokens": input_tokens - 10,
                        "cache_creation_input_tokens": 0,
                        "output_tokens": 50,
                    },
                },
            }) + "\n")


class BurnSessionScopeTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ts_burn_scope_home_")
        self.data = tempfile.mkdtemp(prefix="ts_burn_scope_data_")
        self._env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self._env.start()
        self.proj = os.path.join(self.home, ".claude", "projects", "-Users-x-repo")
        # Another, large session that was active a minute ago.
        self.other = os.path.join(self.proj, "other-session-uuid.jsonl")
        _write_big_transcript(self.other)
        self.new_sid = "11111111-2222-3333-4444-555555555555"
        self.new_path = os.path.join(self.proj, f"{self.new_sid}.jsonl")

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.data, ignore_errors=True)

    def test_missing_own_transcript_never_falls_back_to_newest(self):
        snap = collect_live_burn_snapshot(
            agent="claude_code", session_id=self.new_sid,
            transcript_path=self.new_path, home_dir=self.home,
        )
        self.assertIsNone(snap)

    def test_session_id_only_resolves_own_transcript_not_newest(self):
        _write_big_transcript(self.new_path, input_tokens=4000)
        os.utime(self.other, None)  # other session is the newest file
        snap = collect_live_burn_snapshot(
            agent="claude_code", session_id=self.new_sid, home_dir=self.home,
        )
        self.assertEqual(snap["file_path"], self.new_path)
        self.assertEqual(snap["last_input_tokens"], 4000)

    def test_startup_with_absent_transcript_has_no_size_alert(self):
        msg = get_burn_warnings(
            agent="claude_code", session_id=self.new_sid, transcript_path=self.new_path,
            home_dir=self.home, source="startup", cooldown_seconds=0,
        )
        self.assertIsNone(msg)

    def test_startup_with_empty_transcript_has_no_size_alert(self):
        os.makedirs(self.proj, exist_ok=True)
        open(self.new_path, "w").close()
        msg = get_burn_warnings(
            agent="claude_code", session_id=self.new_sid, transcript_path=self.new_path,
            home_dir=self.home, source="startup", cooldown_seconds=0,
        )
        self.assertIsNone(msg)

    def test_resume_warns_from_its_own_transcript(self):
        _write_big_transcript(self.new_path, input_tokens=350000)
        msg = get_burn_warnings(
            agent="claude_code", session_id=self.new_sid, transcript_path=self.new_path,
            home_dir=self.home, source="resume", cooldown_seconds=0,
        )
        self.assertIsNotNone(msg)
        self.assertIn("350,000", msg)
        self.assertNotIn("321,817", msg)

    def test_resume_with_missing_transcript_does_not_borrow_another(self):
        msg = get_burn_warnings(
            agent="claude_code", session_id=self.new_sid, transcript_path=self.new_path,
            home_dir=self.home, source="resume", cooldown_seconds=0,
        )
        self.assertIsNone(msg)

    def test_anonymous_fallback_suppresses_size_alerts(self):
        # No session id, no transcript path: the newest-file guess may still
        # feed non-size signals, but never a context-size alert.
        msg = get_burn_warnings(agent="claude_code", home_dir=self.home, cooldown_seconds=0)
        self.assertTrue(msg is None or "321,817" not in msg)

    def test_session_start_hook_fresh_startup_has_no_burn_guard(self):
        from hooks import claude_code_hook

        cwd = tempfile.mkdtemp(prefix="ts_burn_scope_cwd_")
        try:
            with patch.dict(os.environ, {"HOME": self.home}):
                res = claude_code_hook.handle("SessionStart", {
                    "session_id": self.new_sid,
                    "transcript_path": self.new_path,
                    "source": "startup",
                    "cwd": cwd,
                })
        finally:
            shutil.rmtree(cwd, ignore_errors=True)
        ctx = res["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("Burn Guard", ctx)
        self.assertNotIn("321,817", ctx)


if __name__ == "__main__":
    unittest.main()
