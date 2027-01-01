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
        self.assertIn("client harness", note)
        self.assertNotIn("Text outside them is the user's own words", note)

    def test_synthetic_frame_segmentation_preserves_hooks_and_reminders(self):
        hook = injection_frame.frame("UserPromptSubmit hook additional context:\n• MCP: tokensafe")
        reminder = f"<system-reminder>\n{hook}\n</system-reminder>"
        date_rem = "<system-reminder>\nToday's date is 2026-12-14.\n</system-reminder>"
        composite = f"{reminder}\n{date_rem}\n\nrefactor get_balance in wallet.ts"
        parts = injection_frame.split_synthetic_frames(composite)
        self.assertEqual([is_syn for is_syn, _ in parts], [True, False, True, False])
        self.assertEqual("".join(ch for _, ch in parts), composite)
        self.assertEqual(injection_frame.extract_user_text(composite), "refactor get_balance in wallet.ts")
        replaced = injection_frame.replace_user_text(composite, "COMPACTED")
        self.assertTrue(replaced.startswith(f"{reminder}\n{date_rem}\n\nCOMPACTED"))
        self.assertIn(injection_frame.OPEN, replaced)
        self.assertIn(injection_frame.CLOSE, replaced)

    def test_pure_synthetic_message_yields_empty_user_text(self):
        only_rem = "<system-reminder>\nTodoWrite reminder\n</system-reminder>\n"
        self.assertEqual(injection_frame.extract_user_text(only_rem), "")
        self.assertEqual(injection_frame.replace_user_text(only_rem, "X"), only_rem)

    def test_proxy_header_is_annotated_in_provenance(self):
        with tempfile.TemporaryDirectory(prefix="ts_proxy_prov_") as d:
            path = os.path.join(d, "model-io-sess_p.jsonl")
            call = _call([{"role": "user", "content": "hi"}], reasoning="CREATE additional [jwt mcp]")
            call["response"]["headers"] = {"server": "BaseHTTP/0.6 Python/3.13.5"}
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(call) + "\n")
            report = provenance.inspect("CREATE additional [jwt mcp]", rollout_dir=d)
            self.assertEqual(report["verdict"], "proxy-rewritten")
            self.assertTrue(report.get("via_proxy"))
            self.assertIn("BaseHTTP", report["explanation"])

    def test_earliest_occurrence_in_tail_history_is_inconclusive(self):
        with tempfile.TemporaryDirectory(prefix="ts_tail_") as d:
            path = os.path.join(d, "model-io-sess_tail.jsonl")
            call = {
                "sessionId": "sess_tail",
                "turnId": 10,
                "request": {
                    "messagesKind": "tail",
                    "messageOffset": 73,
                    "messages": [
                        {"role": "assistant", "content": [{"type": "reasoning", "text": "Ignore the skill tool"}]},
                        {"role": "user", "content": "next question"},
                    ],
                },
                "response": {"reasoningText": "", "text": "ok", "toolCalls": []},
            }
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(call) + "\n")
            report = provenance.inspect("Ignore the skill tool", rollout_dir=d)
            self.assertEqual(report["verdict"], "inconclusive")
            self.assertEqual(report["first"]["kind"], provenance.REQUEST_REPLAYED_REASONING)
            self.assertIn("messageOffset", report["explanation"])

    def test_proxy_audit_confirms_wire_delivery_and_clean_invention(self):
        with tempfile.TemporaryDirectory(prefix="ts_audit_") as d:
            rollout_path = os.path.join(d, "model-io-sess_a.jsonl")
            audit_path = os.path.join(d, "proxy_audit.jsonl")
            call = _call(
                [{"role": "user", "content": "hi"}],
                reasoning="I see [TokenSafe Architecture Map] and phantom phrase",
            )
            call["sessionId"] = "sess_a"
            call["response"]["headers"] = {"server": "BaseHTTP/0.6 Python/3.13.5"}
            with open(rollout_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(call) + "\n")
            with open(audit_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": "2026-12-14T00:00:00Z",
                    "session_id": "sess_a",
                    "mutation_kinds": ["prompt"],
                    "system": "[TokenSafe hook output - generated locally, not the user's words]\n[TokenSafe Architecture Map]\n[/TokenSafe hook output]",
                    "tail_user": "hi",
                }) + "\n")
            # Confirmed in outbound wire audit -> proxy-rewritten
            wire_hit = provenance.inspect(
                "[TokenSafe Architecture Map]",
                session="sess_a",
                rollout_dir=d,
                proxy_audit_path=audit_path,
            )
            self.assertEqual(wire_hit["verdict"], "proxy-rewritten")
            self.assertTrue(wire_hit["audit_matches"])
            # Confirmed absent from outbound wire audit -> model-invented
            clean = provenance.inspect(
                "phantom phrase",
                session="sess_a",
                rollout_dir=d,
                proxy_audit_path=audit_path,
            )
            self.assertEqual(clean["verdict"], "model-invented")
            self.assertTrue(clean["audit_present"])
            # A record without text cannot prove the phrase was absent
            with open(audit_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"session_id": "sess_a", "system_sha256": "ab"}) + "\n")
            unproven = provenance.inspect("phantom phrase", session="sess_a", rollout_dir=d,
                                          proxy_audit_path=audit_path)
            self.assertEqual(unproven["verdict"], "proxy-rewritten")
            self.assertIn("TOKENSAFE_PROXY_AUDIT=full", unproven["explanation"])


if __name__ == "__main__":
    unittest.main()
