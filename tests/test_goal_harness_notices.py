"""The digest goal must be the user's request, not a harness notice."""
import json
import unittest

from tokensafe.history_compactor import (
    HistoryCompactor,
    _apply_transcript_line,
    _command_name,
    _new_fold_state,
)


def _user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


class TestHarnessNoticeIsNotTheGoal(unittest.TestCase):
    STEPS = [_user("Audit the billing module"), _user("Tool loaded.")]

    def test_digest_keeps_the_real_request(self):
        _text, digest = HistoryCompactor.build_orientation_digest(self.STEPS, set(), set(), [])
        self.assertEqual(digest["active_goal"], "Audit the billing module")

    def test_incremental_fold_keeps_the_real_request(self):
        state = _new_fold_state()
        for step in self.STEPS:
            _apply_transcript_line(state, json.dumps(step))
        self.assertEqual(state["goal"], "Audit the billing module")

    def test_a_request_that_mentions_the_notice_still_counts(self):
        steps = [_user("Why does the log print Tool loaded. twice?")]
        _text, digest = HistoryCompactor.build_orientation_digest(steps, set(), set(), [])
        self.assertIn("Why does the log", digest["active_goal"])


class TestCommandName(unittest.TestCase):
    def test_skips_cd_and_assignments(self):
        self.assertEqual(_command_name("cd /repo && go test ./..."), "go")
        self.assertEqual(_command_name("S=/tmp/x; mkdir -p $S"), "mkdir")
        self.assertEqual(_command_name("FOO=1 pytest -q"), "pytest")

    def test_plain_and_cd_only(self):
        self.assertEqual(_command_name("npm test"), "npm")
        self.assertEqual(_command_name("cd /repo"), "cd")
        self.assertEqual(_command_name(""), "")


if __name__ == "__main__":
    unittest.main()
