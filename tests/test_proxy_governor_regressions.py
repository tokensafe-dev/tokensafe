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


class TestReadWindowsFollowEdits(unittest.TestCase):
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
