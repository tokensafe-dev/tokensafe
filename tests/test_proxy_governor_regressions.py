"""Regression tests: proxy tool-result fidelity and auth headers, governor
epoch stability, and read windows that follow edits."""
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tokensafe import proxy
from tokensafe.governor import ContextGovernor

PNG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}
PDF = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}}


def _anthropic_payload():
    return {
        "model": "claude-sonnet-5-5",
        "max_tokens": 1024,
        "messages": [
            {"role": "user", "content": "run it"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "false"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "exit 1"},
            ]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "Read", "input": {"path": "a.png"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": "image"}, PNG]},
            ]},
            {"role": "user", "content": [PDF]},
        ],
    }


class TestProxyToolResults(unittest.TestCase):
    def _roundtrip(self):
        internal = proxy._translate_anthropic_payload_to_openai(_anthropic_payload())
        return internal, proxy._translate_openai_payload_to_anthropic(internal)

    def _tool_results(self, out):
        blocks = []
        for msg in out["messages"]:
            if isinstance(msg.get("content"), list):
                blocks += [b for b in msg["content"] if b.get("type") == "tool_result"]
        return {b["tool_use_id"]: b for b in blocks}

    def test_is_error_survives_the_roundtrip(self):
        _internal, out = self._roundtrip()
        results = self._tool_results(out)
        self.assertTrue(results["t1"].get("is_error"))
        self.assertNotIn("is_error", results["t2"])
        self.assertEqual(results["t1"]["content"], "exit 1")  # plain string stays a string

    def test_images_inside_tool_results_survive(self):
        _internal, out = self._roundtrip()
        content = self._tool_results(out)["t2"]["content"]
        self.assertIsInstance(content, list)
        self.assertIn(PNG, content)

    def test_user_document_blocks_survive(self):
        _internal, out = self._roundtrip()
        flat = [b for m in out["messages"] if isinstance(m.get("content"), list) for b in m["content"]]
        self.assertIn(PDF, flat)

    def test_openai_upstream_gets_no_side_channels_but_sees_the_error(self):
        internal, _out = self._roundtrip()
        proxy._strip_anthropic_side_channels(internal)
        blob = repr(internal)
        self.assertNotIn("_tokensafe_", blob)
        tool_msgs = [m for m in internal["messages"] if m.get("role") == "tool"]
        self.assertTrue(tool_msgs[0]["content"].startswith("[tool error]"))


class TestAnthropicHeaders(unittest.TestCase):
    def test_oauth_token_stays_bearer_and_beta_is_forwarded(self):
        client = {"anthropic-beta": "oauth-2025-04-20,interleaved-thinking-2025-05-14"}
        h = proxy._anthropic_upstream_headers(client, "Bearer sk-ant-oat01-abc", "")
        self.assertEqual(h["Authorization"], "Bearer sk-ant-oat01-abc")
        self.assertNotIn("x-api-key", h)
        self.assertEqual(h["anthropic-beta"], client["anthropic-beta"])
        self.assertEqual(h["anthropic-version"], "2023-06-01")

    def test_api_key_bearer_moves_to_x_api_key(self):
        h = proxy._anthropic_upstream_headers({}, "Bearer sk-ant-api03-xyz", "")
        self.assertEqual(h["x-api-key"], "sk-ant-api03-xyz")
        self.assertNotIn("Authorization", h)

    def test_client_x_api_key_and_version_win(self):
        h = proxy._anthropic_upstream_headers(
            {"x-api-key": "k1", "anthropic-version": "2024-01-01"}, "Bearer other", "server"
        )
        self.assertEqual(h["x-api-key"], "k1")
        self.assertEqual(h["anthropic-version"], "2024-01-01")

    def test_non_streaming_timeout_covers_long_generations(self):
        self.assertGreaterEqual(proxy._upstream_timeout(False), 600.0)
        with patch.dict(os.environ, {"TOKENSAFE_UPSTREAM_TIMEOUT": "900"}):
            self.assertEqual(proxy._upstream_timeout(False), 900.0)


class TestGovernorEpochs(unittest.TestCase):
    def setUp(self):
        ContextGovernor._EPOCHS.clear()

    def _history(self, turns):
        msgs = [{"role": "system", "content": "sys"}]
        for i in range(turns):
            msgs.append({"role": "user", "content": f"goal {i}\n" + "x " * 400})
            msgs.append({"role": "assistant", "content": f"answer {i} " + "y " * 400})
        return msgs

    def _govern(self, msgs):
        with patch.object(ContextGovernor, "resolve_epoch_limit", return_value=4000), \
                patch("tokensafe.governor.MetricsTracker"):
            return ContextGovernor.govern_messages(msgs, session_id="t", append_only=True)

    def test_empty_user_message_does_not_crash(self):
        msgs = self._history(6)
        msgs.insert(3, {"role": "user", "content": ""})
        out, stats = self._govern(msgs)
        self.assertTrue(stats["epoch_rollover"])

    def test_rollover_prefix_is_byte_stable_across_turns(self):
        hist = self._history(8)
        first, _ = self._govern([dict(m) for m in hist])
        hist += [{"role": "user", "content": "next"}, {"role": "assistant", "content": "ok"}]
        second, stats = self._govern([dict(m) for m in hist])
        self.assertIn("epoch_reuse", stats["actions"])
        # System prompt + ledger + every turn kept by the first rollover are identical.
        self.assertEqual(second[:len(first)], first)


    def test_epoch_summary_skips_synthetic_frames_and_markers(self):
        from tokensafe import injection_frame
        hook = injection_frame.frame("UserPromptSubmit hook additional context:\n• MCP")
        msgs = [
            {"role": "user", "content": f"<system-reminder>\n{hook}\n</system-reminder>"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": f"<system-reminder>\n{hook}\n</system-reminder>\nfix login bug"},
            {"role": "assistant", "content": "done"},
        ]
        summary = ContextGovernor._epoch_summary(msgs, "Epoch Ledger")
        self.assertIn("- fix login bug", summary)
        self.assertNotIn("UserPromptSubmit", summary)
        self.assertNotIn(injection_frame.OPEN, summary)
        self.assertNotIn("<system-reminder>", summary)

    def test_multiline_user_task_preserved_in_recent_turns_during_tool_loop(self):
        """Regression for sess_37f4b0ab: multiline user prompt must not vanish after 2 tool rounds."""
        msgs = self._history(6)
        task_prompt = (
            "Моё сообщение было:\n\n"
            "[$design-taste-frontend](/skills/design-taste-frontend/SKILL.md)\n"
            "Мне кажется, что у нас сейчас сайт выглядит как из начала 2000х. "
            "Ты что-то сможешь с этим сделать?"
        )
        msgs.extend([
            {"role": "user", "content": task_prompt},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "Skill", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "skill loaded"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "Read", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c2", "content": "file contents"},
        ])
        out, stats = self._govern(msgs)
        self.assertIn("epoch_rollover", stats["actions"])
        # The active multiline user prompt must remain verbatim in recent turns!
        user_texts = [str(m.get("content") or "") for m in out if m.get("role") == "user"]
        self.assertTrue(
            any("Мне кажется, что у нас сейчас сайт" in t for t in user_texts),
            f"Active multiline user task was dropped from recent turns: {out}",
        )

    def test_long_tool_loop_keeps_latest_8_goals_and_full_active_request_in_ledger(self):
        """Regression for sess_bde6d325: >8 user turns + long tool loop must keep recent goals and full active prompt."""
        msgs = [{"role": "system", "content": "sys"}]
        for i in range(10):
            msgs.append({"role": "user", "content": f"user goal {i}"})
            msgs.append({"role": "assistant", "content": f"reply {i}"})
        active_task = "Давай сделаем:\n1. Вернуть напоминание в PreToolUse\n2. Свернуть старые скриншоты"
        msgs.append({"role": "user", "content": active_task})
        # Inject ZCode harness noise + bulky tool loop that exceeds max_budget on its own.
        msgs.append({"role": "user", "content": "The TodoWrite tool hasn't been used recently. Consider using it."})
        for i in range(12):
            msgs.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": f"tc_{i}", "type": "function", "function": {"name": "Bash", "arguments": "{}"}},
            ]})
            msgs.append({"role": "tool", "tool_call_id": f"tc_{i}", "content": "output " * 450})

        out, stats = self._govern(msgs)
        self.assertIn("epoch_rollover", stats["actions"])
        ledger = out[1]["content"]
        # Keeps the LATEST 8 goals (not the oldest 8), skipping TodoWrite noise.
        self.assertNotIn("user goal 0", ledger)
        self.assertIn("user goal 9", ledger)
        self.assertNotIn("TodoWrite", ledger)
        # Full multiline active user request survives verbatim inside the ledger.
        self.assertIn("Active user request (verbatim):", ledger)
        self.assertIn("1. Вернуть напоминание в PreToolUse", ledger)
        self.assertIn("2. Свернуть старые скриншоты", ledger)

    def test_epoch_reuse_survives_tool_fold_thinking_fold_and_system_hook_drift(self):
        """Regression for bde6d325 rollover thrashing: folds in middle_turns or dynamic hooks must not break epoch_reuse."""
        from tokensafe import injection_frame
        hook_v1 = injection_frame.frame("[TokenSafe Anti-Stuck Guard]\n• 1m ago: cmd failed")
        hook_v2 = injection_frame.frame("[TokenSafe Anti-Stuck Guard]\n• 2m ago: cmd failed")
        msgs = [
            {"role": "system", "content": f"{hook_v1}\nStatic system prompt."},
        ]
        for i in range(6):
            msgs.append({"role": "user", "content": f"goal {i} " + "a " * 300})
            msgs.append({
                "role": "assistant",
                "content": f"step {i}",
                "_tokensafe_thinking": [{"type": "thinking", "thinking": "deep thought " * 200}],
                "tool_calls": [{"id": f"call_{i}", "type": "function", "function": {"name": "Bash", "arguments": "{}"}}],
            })
            msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "content": "big output " * 300})
        msgs.append({"role": "user", "content": "final active question"})
        msgs.append({"role": "assistant", "content": "working on it"})

        first, st1 = self._govern([dict(m) for m in msgs])
        self.assertIn("epoch_rollover", st1["actions"])

        # Simulate next turn: system hook timestamp rotated, old tool body folded,
        # old thinking folded, and a new turn appended at the tail.
        mutated = [dict(m) for m in msgs]
        mutated[0]["content"] = f"{hook_v2}\nStatic system prompt."
        mutated[3]["content"] = "[TokenSafe Ledger: Bash folded]"
        mutated[2]["_tokensafe_thinking"] = [{"type": "text", "text": "[TokenSafe: aged thinking folded]"}]
        mutated.append({"role": "user", "content": "follow up"})
        mutated.append({"role": "assistant", "content": "ok"})

        second, st2 = self._govern(mutated)
        self.assertIn("epoch_reuse", st2["actions"])
        # The Epoch Ledger text itself must be byte-identical across turns!
        self.assertEqual(second[1]["content"], first[1]["content"])

    def test_aged_tool_screenshots_folded_while_recent_survive(self):
        from tokensafe.result_ledger import FOLD_MARKER, fold_tool_results
        big_b64 = "A" * 50000
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "inspect screenshots"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "img_old", "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "/tmp/shot1.png"}'}},
            ]},
            {"role": "tool", "tool_call_id": "img_old", "content": "image loaded",
             "_tokensafe_media": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": big_b64}}]},
            {"role": "assistant", "content": "looks outdated"},
            {"role": "user", "content": "check next"},
            {"role": "assistant", "content": "checking"},
            {"role": "user", "content": "check final"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "img_new", "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "/tmp/shot2.png"}'}},
            ]},
            {"role": "tool", "tool_call_id": "img_new", "content": "image loaded",
             "_tokensafe_media": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": big_b64}}]},
        ]
        out, stats = fold_tool_results(msgs, keep_recent=4, record_metrics=False)
        self.assertEqual(stats["media_folded"], 1)
        old_msg = [m for m in out if m.get("tool_call_id") == "img_old"][0]
        new_msg = [m for m in out if m.get("tool_call_id") == "img_new"][0]
        self.assertNotIn("_tokensafe_media", old_msg)
        self.assertIn(FOLD_MARKER, old_msg["content"])
        self.assertIn("aged image", old_msg["content"])
        self.assertIn("_tokensafe_media", new_msg)

    def test_short_russian_prompt_not_mangled_by_proxy_replace(self):
        import io
        import json
        from unittest.mock import MagicMock

        captured = []

        class _FakeResp:
            status = 200
            def read(self):
                return json.dumps({"id": "r1", "usage": {"input_tokens": 100, "cache_read_input_tokens": 0}}).encode("utf-8")
            def getheaders(self):
                return [("Content-Type", "application/json")]
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        ru_prompt = "Можешь мне дать промпт для другого агента, чтобы он доделал эту задачу?"
        body = json.dumps({
            "model": "claude-sonnet-4-5",
            "messages": [
                {"role": "system", "content": "Static system prompt."},
                {"role": "user", "content": ru_prompt},
            ],
        }).encode("utf-8")
        handler = proxy.TokenSafeProxyHandler.__new__(proxy.TokenSafeProxyHandler)
        handler.headers = {"Content-Length": str(len(body)), "Authorization": "Bearer test-key"}
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        with patch.dict(os.environ, {"TOKENSAFE_UPSTREAM_URL": "https://api.anthropic.com/v1/messages"}), \
             patch("urllib.request.urlopen", side_effect=lambda req, timeout=30.0: (captured.append(json.loads(req.data.decode("utf-8"))), _FakeResp())[1]):
            handler.handle_chat_completions()

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["messages"][0]["content"], ru_prompt)
    def setUp(self):
        from tokensafe import mcp_server
        self.m = mcp_server
        self.ws = tempfile.mkdtemp()
        self.path = os.path.join(self.ws, "a.py")
        body = ["def a():", "    return None", ""] + [f"x{i} = {i}" for i in range(20)] + \
               ["def b():", "    return None", ""]
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(body) + "\n")
        with self.m._LAST_READ_WINDOWS_LOCK:
            self.m._LAST_READ_WINDOWS.clear()
            self.m._READ_SNAPSHOTS.clear()

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_window_shifts_after_lines_are_inserted_above(self):
        # Agent read def b (lines 24-25), which holds one of two `return None`.
        self.m._remember_read_window(self.path, 24, 25)
        with open(self.path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        lines[3:3] = [f"inserted_{i} = {i}" for i in range(30)]
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        edits = [{"path": "a.py", "hunks": [{"target": "    return None", "replacement": ["    return 1"]}]}]
        scoped, notes = self.m._autoscope_edits(edits, self.ws)
        hunk = scoped[0]["hunks"][0]
        self.assertEqual((hunk["start_line"], hunk["end_line"]), (54, 55))
        self.assertTrue(notes)

    def test_deleted_window_is_dropped(self):
        self.assertEqual(self.m._remap_windows([(2, 3)], ["a", "b", "c", "d"], ["a", "d"]), [])


if __name__ == "__main__":
    unittest.main()
