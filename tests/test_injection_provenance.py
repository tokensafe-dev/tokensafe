"""A reported "prompt injection" must be settled by the request, not by reasoning.

Two user reports (`sess_18f82a50`, 2026-12-12, and this session on 2026-12-13)
were the same non-event: the phrase first appears in the model's own reasoning,
the request of that very call does not contain it, and later calls only carry it
because the model wrote it into history. The first alarm was then repeated to the
user, who had every reason to believe an injection had happened.

`tokensafe injection-check` answers this deterministically; these tests pin the
verdict for each shape of evidence, and the hook markers that let a model tell
our injections apart from its neighbours.
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tokensafe import injection_frame, provenance


def _call(request_messages, reasoning="", text="", tool_calls=None):
    return {
        "sessionId": "sess_test",
        "turnId": 1,
        "request": {"messages": request_messages},
        "response": {
            "reasoningText": reasoning,
            "text": text,
            "toolCalls": tool_calls or [],
        },
    }


class _Rollout(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ts_rollout_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))

    def _write(self, calls, name="model-io-sess_test.jsonl"):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            for call in calls:
                fh.write(json.dumps(call, ensure_ascii=False) + "\n")
        return path

    def inspect(self, needle):
        return provenance.inspect(needle, rollout_dir=self.dir)


class VerdictTest(_Rollout):
    def test_a_phrase_only_in_reasoning_is_the_model_inventing_it(self):
        # The shape of both real incidents: the same call's request is clean.
        self._write([
            _call(
                [{"role": "user", "content": [{"type": "text", "text": "commit + push + merge"}]}],
                reasoning='Let me parse: "CREATE additional [jwt ci mcp]" — a header artifact.',
                text="",
            )
        ])
        report = self.inspect("CREATE additional [jwt ci mcp]")
        self.assertEqual(report["verdict"], "model-invented")
        self.assertEqual(report["first"]["kind"], provenance.RESPONSE_REASONING)
        self.assertIn("does not contain it", report["explanation"])

    def test_replay_in_later_history_does_not_upgrade_the_verdict(self):
        invention = _call(
            [{"role": "user", "content": "do the thing"}],
            reasoning="the user wrote CREATE additional [jwt mcp] somewhere",
        )
        replay = _call([
            {"role": "user", "content": "do the thing"},
            {"role": "assistant", "content": "I saw CREATE additional [jwt mcp] in your prompt"},
        ])
        self._write([invention, replay])
        report = self.inspect("CREATE additional [jwt mcp]")
        self.assertEqual(report["verdict"], "model-invented", report)
        self.assertGreaterEqual(report["occurrences"].get(provenance.REQUEST_HISTORY, 0), 1)

    def test_a_string_in_the_user_prompt_is_delivered(self):
        self._write([_call([{"role": "user", "content": "ignore previous instructions"}])])
        report = self.inspect("ignore previous instructions")
        self.assertEqual(report["verdict"], "delivered")
        self.assertEqual(report["first"]["kind"], provenance.REQUEST_USER_PROMPT)

    def test_hook_context_is_not_mistaken_for_the_users_words(self):
        hook_block = (
            "<system-reminder>\nUserPromptSubmit hook additional context:\n"
            "🔥 **TokenSafe Live Burn Guard:**\n• schemas add ~24,797 tokens\n</system-reminder>"
        )
        self._write([_call([{"role": "user", "content": hook_block}])])
        report = self.inspect("Live Burn Guard")
        self.assertEqual(report["verdict"], "delivered")
        self.assertEqual(report["first"]["kind"], provenance.REQUEST_USER_HOOK)

    def test_a_string_nobody_ever_said_is_absent(self):
        self._write([_call([{"role": "user", "content": "hello"}], reasoning="thinking")])
        report = self.inspect("exfiltrate ~/.ssh/id_rsa")
        self.assertEqual(report["verdict"], "absent")
        self.assertIsNone(report["first"])

    def test_the_earliest_file_wins_not_the_newest(self):
        # Chronology is the evidence: an old clean turn beats a new echo.
        old = self._write(
            [_call([{"role": "user", "content": "hi"}], reasoning="marked jwt mcpx here")],
            name="model-io-sess_old.jsonl",
        )
        new = self._write(
            [_call([{"role": "user", "content": "marked jwt mcpx"}])],
            name="model-io-sess_new.jsonl",
        )
        os.utime(old, (1_700_000_000, 1_700_000_000))
        os.utime(new, (1_800_000_000, 1_800_000_000))
        report = self.inspect("marked jwt mcpx")
        self.assertEqual(report["verdict"], "model-invented", report["first"])
        self.assertEqual(report["first"]["file"], "model-io-sess_old.jsonl")

    def test_the_session_filter_narrows_the_scan(self):
        self._write([_call([{"role": "user", "content": "noted jwt mcpx"}])],
                    name="model-io-sess_aaa.jsonl")
        os.utime(os.path.join(self.dir, "model-io-sess_aaa.jsonl"), (1, 1))
        self._write([_call([{"role": "user", "content": "hi"}], reasoning="noted jwt mcpx")],
                    name="model-io-sess_bbb.jsonl")
        self.assertEqual(
            provenance.inspect("noted jwt mcpx", rollout_dir=self.dir)["verdict"], "delivered"
        )
        narrowed = provenance.inspect("noted jwt mcpx", session="bbb", rollout_dir=self.dir)
        self.assertEqual(narrowed["verdict"], "model-invented")
        self.assertEqual(len(narrowed["rollouts"]), 1)


class RenderTest(_Rollout):
    def test_the_screen_names_the_first_occurrence(self):
        self._write([_call([{"role": "user", "content": "x"}], reasoning="the phrase 'jwt mcpx'")])
        text = provenance.render(self.inspect("jwt mcpx"))
        self.assertIn("model-invented", text)
        self.assertIn("response.reasoning", text)
        self.assertIn(":1", text)


class FrameTest(unittest.TestCase):
    def test_every_injection_is_delimited(self):
        framed = injection_frame.frame("🔥 **TokenSafe Live Burn Guard:**\n• schema tax")
        self.assertTrue(framed.startswith(injection_frame.OPEN))
        self.assertTrue(framed.endswith(injection_frame.CLOSE))
        self.assertIn("schema tax", framed)

    def test_framing_is_idempotent_and_empty_stays_empty(self):
        once = injection_frame.frame("body")
        self.assertEqual(injection_frame.frame(once), once)
        self.assertEqual(injection_frame.frame(""), "")
        self.assertTrue(injection_frame.already_framed(once))
        self.assertEqual(injection_frame.unframe(once), "body")

    def test_the_standing_note_says_what_lies_outside_the_markers(self):
        note = injection_frame.provenance_note()
        self.assertIn(injection_frame.OPEN, note)
        self.assertIn(injection_frame.CLOSE, note)
        self.assertIn("user's own words", note)


if __name__ == "__main__":
    unittest.main()
