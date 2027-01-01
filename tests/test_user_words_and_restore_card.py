"""Who said what, when a compaction happened, and how large the window is."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import compaction_recovery as recovery
from tokensafe import test_failure_compactor
from tokensafe.governor import ContextBudget, ContextGovernor
from tokensafe.history_compactor import HistoryCompactor, _is_injected_prompt, typed_words
from tokensafe.metrics import MetricsTracker
from tokensafe.result_ledger import _compact_command_result
from tokensafe.usage_ledger import update_from_transcript

MID_TURN = (
    "<system-reminder>\nThe user sent a new message while you were working:\n{}\n\n"
    "This is how Claude Code surfaces messages the user sends mid-turn.\n</system-reminder>"
)
OTHER_SENDERS = (
    "Another Claude session sent a message:\nplease rename the module",
    "[Subagent hand-back]\nthe audit is finished",
    "[SYSTEM NOTIFICATION - NOT USER INPUT]\na timer fired",
    "<task-notification>\n<status>completed</status>\n</task-notification>",
)


class UserWordsTest(unittest.TestCase):
    def test_a_mid_turn_message_is_unwrapped(self):
        words = "stop, use sqlite\n\nand keep the tests"
        self.assertEqual(typed_words(MID_TURN.format(words)), words)
        self.assertEqual(
            typed_words(f"The user sent a new message while you were working:\n{words}\n\n"
                        "Address this before completing your current task."),
            words,
        )

    def test_other_frames_are_dropped_and_plain_text_is_untouched(self):
        self.assertEqual(typed_words("<system-reminder>\nToday is Monday\n</system-reminder>\nfix it"), "fix it")
        quoted = 'why does it print "The user sent a new message while you were working:" twice?'
        self.assertEqual(typed_words(quoted), quoted)

    def test_the_digest_goal_is_what_the_user_wrote(self):
        for noise in OTHER_SENDERS + ("Tool loaded.",):
            with self.subTest(noise=noise[:24]):
                steps = [
                    {"role": "user", "content": "build the importer"},
                    {"role": "assistant", "content": "working on it"},
                    {"role": "user", "content": MID_TURN.format("make the importer idempotent")},
                    {"role": "user", "content": noise},
                ]
                digests = [HistoryCompactor.build_orientation_digest(steps, set(), set(), [])[0], self.fold(steps)]
                for digest in digests:
                    self.assertIn("make the importer idempotent", digest)
                    self.assertNotIn("while you were working", digest)
                    self.assertNotIn(noise.splitlines()[0], digest)
                self.assertTrue(_is_injected_prompt(noise))

    def fold(self, steps):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": tmp}):
            path = os.path.join(tmp, "t.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                handle.writelines(json.dumps({"type": step["role"], "message": step}) + "\n" for step in steps)
            return str(HistoryCompactor._transcript_state(path)["goal_full"])

    def test_the_epoch_ledger_keeps_a_mid_turn_message_beside_a_tool_result(self):
        turns = [
            {"role": "user", "content": "build the importer"},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                {"type": "text", "text": MID_TURN.format("never touch table users")},
            ]},
        ]
        self.assertIn("never touch table users", ContextGovernor._epoch_summary(turns, "L", has_recent_user=True))

    def test_the_epoch_ledger_labels_other_senders(self):
        turns = [{"role": "user", "content": "build the importer"}]
        turns += [{"role": "user", "content": text} for text in OTHER_SENDERS[:3] + ("Tool loaded.",)]
        ledger = ContextGovernor._epoch_summary(turns, "L", has_recent_user=False)
        goals, rest = ledger.split("Latest messages from other agents", 1)
        self.assertIn("build the importer", goals)
        self.assertNotIn("rename the module", goals)
        self.assertIn("rename the module", rest)
        self.assertNotIn("Tool loaded.", ledger)


class RestoreCardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_card_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.tmp,
            "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        self.path = os.path.join(self.tmp, "t.jsonl")
        self.write({"type": "user", "message": {"role": "user", "content": "build the importer"}},
                   {"type": "assistant", "message": {"role": "assistant", "content": "working on it"}})

    def write(self, *records):
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(rec) + "\n" for rec in records)

    def call(self, context, **extra):
        self.write({"type": "assistant", "message": {
            "role": "assistant", "model": "m", "content": "x",
            "usage": {"input_tokens": context, "output_tokens": 5}}, **extra})

    def measure(self):
        return update_from_transcript(self.path, "claude", "s", tracker=MetricsTracker())

    def card(self):
        return recovery.consume_digest("s", self.path, "claude", cwd=self.tmp)

    def boundary(self):
        self.write({"type": "system", "subtype": "compact_boundary"})

    def test_a_subagent_prompt_is_not_a_compaction(self):
        self.call(120_000)
        self.call(9_000, isSidechain=True)
        row = self.measure()
        self.assertIsNone(recovery.read_pending("s"))
        self.assertEqual((row["compactions"], row["last_context_tokens"]), (0, 120_000))

    def test_a_helper_call_is_not_a_compaction(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            for size, source in ((120_000, "main_turn"), (4_000, "target_completion_verification")):
                handle.write(json.dumps({"querySource": source, "response": {
                    "usage": {"inputTokens": size, "outputTokens": 5}, "text": "x"}}) + "\n")
        update_from_transcript(self.path, "zcode", "s", tracker=MetricsTracker())
        self.assertIsNone(recovery.read_pending("s"))

    def test_only_a_drop_that_lasts_arms_the_card(self):
        for size in (120_000, 9_000, 121_000):
            self.call(size)
        self.measure()
        self.assertIsNone(recovery.read_pending("s"))
        self.call(20_000)
        self.measure()
        self.assertEqual(recovery.read_pending("s")["reason"], "context_drop")

    def test_one_compaction_gives_one_card_when_the_boundary_comes_late(self):
        recovery.mark_pending("s", self.path, agent="claude", reason="pre_compact")
        self.assertIsNotNone(self.card())
        self.boundary()
        self.assertIsNone(self.card())
        recovery.mark_pending("s", self.path, agent="claude", reason="context_drop")
        self.assertIsNone(self.card())
        self.boundary()
        self.assertIsNotNone(self.card())
        self.assertIsNone(self.card())

    def test_one_compaction_gives_one_card_without_any_boundary(self):
        recovery.mark_pending("s", self.path, agent="claude", reason="pre_compact")
        self.assertIsNotNone(self.card())
        recovery.mark_pending("s", self.path, agent="claude", reason="context_drop")
        self.assertIsNone(self.card())

    def test_a_boundary_keeps_its_identity_as_the_transcript_grows(self):
        filler = [{"type": "assistant", "message": {"content": "y" * 900}}] * 200
        self.write(*filler)
        self.boundary()
        first = recovery._latest_checkpoint_step(self.path)
        for lines in (20, 60, 200):
            self.write(*filler[:lines])
            self.assertEqual(recovery._latest_checkpoint_step(self.path), first)
        self.boundary()
        self.assertGreater(recovery._latest_checkpoint_step(self.path), first)


@unittest.skipUnless(hasattr(test_failure_compactor, "keep_failing_names"), "needs keep_failing_names")
class FailingNamesTest(unittest.TestCase):
    def test_a_test_that_fails_mid_output_stays_named(self):
        lines = [f"line {i} of the build log" for i in range(400)]
        lines[200] = "FAILED tests/test_orders.py::test_refund - AssertionError: 3 != 4"
        folded = _compact_command_result("\n".join(lines))
        self.assertLess(len(folded), 4000)
        self.assertIn("test_refund", folded)


class WindowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_window_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.tmp, "TOKENSAFE_TELEMETRY_DISABLED": "1"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TOKENSAFE_CONTEXT_WINDOW", None)
        os.environ.pop("TOKENSAFE_CONTEXT_CEILING", None)
        self.tracker = MetricsTracker(db_path=os.path.join(self.tmp, "m.db"))

    def budget(self, model, used, **kw):
        return ContextBudget.estimate(self.tracker, "s", model=model, prompt_tokens=used, **kw)

    def test_named_models_use_their_published_window(self):
        for model, window in (("claude-opus-4-6", 1_000_000), ("claude-sonnet-5-6", 1_000_000),
                              ("claude-haiku-5-5", 1_000_000), ("claude-haiku-4-5", 200_000),
                              ("claude-sonnet-4-5-20250929", 200_000)):
            self.assertEqual(ContextBudget.resolve_window(model), window, model)

    def test_a_guessed_window_never_warns_and_a_known_one_does(self):
        self.assertEqual(self.budget("claude", 170_000)["threshold"], "notice")
        self.assertEqual(self.budget("", 170_000)["threshold"], "notice")
        self.assertEqual(self.budget("claude-haiku-4-5", 170_000)["threshold"], "critical")
        self.assertEqual(self.budget("claude", 170_000, window_tokens=200_000)["threshold"], "critical")

    def test_the_largest_prompt_of_the_session_settles_the_window(self):
        self.tracker.upsert_usage(session_id="s", agent="claude", model="claude", source="measured",
                                  llm_turns=1, tool_calls=0, input_tokens=1, cache_read_tokens=0,
                                  output_tokens=1, reasoning_chars=0, visible_chars=0, offset=1,
                                  peak_context_tokens=430_000)
        self.assertEqual(self.budget("claude", 120_000)["window_tokens"], 1_000_000)


if __name__ == "__main__":
    unittest.main()
