"""Phase 4 tests: inline search snippets, context pack, delta re-read, subagent handoff & epoch rollover."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import file_state
from tokensafe.burn_monitor import plan_epoch_rollover
from tokensafe.mcp.search_tools import _build_task_context_pack, _inline_match_snippets
from tokensafe.session_handoff import build_subagent_capsule
from tokensafe.tokenizer import count_tokens


class TestPhase4ReplayAndSteps(unittest.TestCase):
    def test_inline_search_snippets_and_context_pack(self):
        with tempfile.TemporaryDirectory() as td:
            src_path = os.path.join(td, "service.py")
            lines = [f"def helper_{i}():\n    return {i}\n" for i in range(60)]
            lines[20] = "def target_auth_check(token: str) -> bool:\n    return bool(token)\n"
            with open(src_path, "w") as f:
                f.write("\n".join(lines))
            matches = [{"file": "service.py", "line": 61}]
            snip = _inline_match_snippets(matches, td)
            self.assertIn("target_auth_check", snip)
            self.assertIn("ver=", snip)
            pack = _build_task_context_pack(matches, td, query="target_auth_check", budget_tokens=900)
            self.assertIn("TokenSafe Context Pack", pack)
            self.assertIn("service.py", pack)
            self.assertLessEqual(count_tokens(pack), 950)

    def test_delta_read_unmodified_diff_and_clear(self):
        with tempfile.TemporaryDirectory() as td:
            with patch("tokensafe.file_state.resolve_data_dir", return_value=td):
                text_v1 = "\n".join(f"line {i}: payload content for testing delta re-read" for i in range(40))
                file_state.record_read_slice("s1", "/tmp/a.py", "sym", "sha1", text_v1, step_no=2)
                # Same hash & text -> UNMODIFIED
                d_same = file_state.check_read_delta("s1", "/tmp/a.py", "sym", "sha1", text_v1)
                self.assertIsNotNone(d_same)
                self.assertIn("UNMODIFIED", d_same)
                # Small 1-line edit -> unified diff < 40%
                text_v2 = text_v1.replace("line 20: payload", "line 20: UPDATED")
                d_diff = file_state.check_read_delta("s1", "/tmp/a.py", "sym", "sha2", text_v2)
                self.assertIsNotNone(d_diff)
                self.assertIn("modified (+1/-1)", d_diff)
                self.assertIn("UPDATED", d_diff)
                # Clear on compaction
                removed = file_state.clear_session_read_deltas("s1")
                self.assertEqual(removed, 1)
                self.assertIsNone(file_state.check_read_delta("s1", "/tmp/a.py", "sym", "sha2", text_v2))

    def test_subagent_handoff_capsule_is_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            cap = build_subagent_capsule(td, session_id="sess1", max_tokens=600)
            self.assertEqual(cap["session_id"], "sess1")
            self.assertLessEqual(count_tokens(json.dumps(cap)), 600)

    def test_epoch_rollover_coordinates_joint_roi(self):
        big_tool = "\n".join(f"line {i}: some tool output payload data from a real file read" for i in range(250))
        messages = [
            {"role": "user", "content": "Investigate"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "read_file", "arguments": "{\"path\":\"a.py\"}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": big_tool},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "step 2"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "function": {"name": "read_file", "arguments": "{\"path\":\"b.py\"}"}}]},
            {"role": "tool", "tool_call_id": "c2", "content": "short"},
            {"role": "assistant", "content": "ok2"},
            {"role": "user", "content": "step 3"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c3", "function": {"name": "read_file", "arguments": "{\"path\":\"c.py\"}"}}]},
            {"role": "tool", "tool_call_id": "c3", "content": "short"},
            {"role": "assistant", "content": "ok3"},
            {"role": "user", "content": "step 4"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c4", "function": {"name": "read_file", "arguments": "{\"path\":\"d.py\"}"}}]},
            {"role": "tool", "tool_call_id": "c4", "content": "short"},
        ]
        out, meta = plan_epoch_rollover(messages, model="deepseek-chat", provider="deepseek", cache_warm=False)
        self.assertTrue(meta["applied"], f"Expected epoch rollover applied, got: {meta}")
        self.assertGreater(meta["saved_tokens"], 500)
        self.assertIn("tool_ledger", meta["breakdown"])


if __name__ == "__main__":
    unittest.main()
