"""Two proxy-side honesty fixes.

1. Media travelling inside a tool result (a Read of a PNG, a screenshot) has no
   OpenAI tool-message equivalent. Dropping it silently made the model believe
   it had seen the image; the omission is now stated in the text.
2. `frozen_from` marks where the warm-cached prefix ends, so the tool-result
   ledger can still fold the uncached tail instead of deferring every fold for
   as long as the session stays cached.
"""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.proxy import _strip_anthropic_side_channels
from tokensafe.result_ledger import FOLD_MARKER, fold_tool_results


def _big_code(lines: int = 240) -> str:
    return "\n".join(
        f"def process_payload_{i}(request, response):\n    return validate_and_transform(request, response, mode={i})"
        for i in range(lines // 2)
    )


def _messages():
    big = _big_code()
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "start the work"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_old_read", "type": "function",
             "function": {"name": "read_file", "arguments": json.dumps({"path": "/tmp/app/main.py"})}},
        ]},
        {"role": "tool", "tool_call_id": "call_old_read", "content": big},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_old_cmd", "type": "function",
             "function": {"name": "Bash", "arguments": json.dumps({"command": "pytest -q"})}},
        ]},
        {"role": "tool", "tool_call_id": "call_old_cmd",
         "content": "rootdir: /app\ncollected 5 items\n" +
                    "\n".join(f"tests/test_module_{i}.py::test_case_{i} PASSED in 0.{i:02d}s" for i in range(60)) +
                    "\n==== 5 passed in 0.15s ===="},
        {"role": "assistant", "content": "interim answer"},
        {"role": "user", "content": "continue"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_recent", "type": "function",
             "function": {"name": "read_file", "arguments": json.dumps({"path": "/tmp/app/recent.py"})}},
        ]},
        {"role": "tool", "tool_call_id": "call_recent", "content": _big_code(90)},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "one more tiny check"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_tiny", "type": "function",
             "function": {"name": "list_dir", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_tiny", "content": "src/\ntests/\nREADME.md"},
    ]


class TestMediaOmissionIsVisible(unittest.TestCase):
    def test_tool_media_becomes_a_marker(self):
        payload = {"messages": [{
            "role": "tool",
            "tool_call_id": "call_img",
            "content": "screenshot attached",
            "_tokensafe_media": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}},
            ],
        }]}
        _strip_anthropic_side_channels(payload)
        msg = payload["messages"][0]
        self.assertNotIn("_tokensafe_media", msg)
        self.assertIn("1 image block omitted", msg["content"])
        self.assertIn("You did not see this content", msg["content"])
        # The real text still travels ahead of the marker's tail.
        self.assertIn("screenshot attached", msg["content"])

    def test_error_flag_keeps_its_leading_position(self):
        payload = {"messages": [{
            "role": "tool", "content": "boom",
            "_tokensafe_is_error": True,
            "_tokensafe_media": [{"type": "image"}, {"type": "image"}],
        }]}
        _strip_anthropic_side_channels(payload)
        content = payload["messages"][0]["content"]
        self.assertTrue(content.startswith("[tool error]"), content)
        self.assertIn("2 image blocks omitted", content)

    def test_anthropic_only_block_is_marked_and_keeps_block_shape(self):
        payload = {"messages": [{
            "role": "user",
            "content": [
                {"type": "_tokensafe_block", "block": {"type": "document", "source": {"type": "base64", "data": "AA"}}},
                {"type": "text", "text": "what does the contract say?"},
            ],
        }]}
        _strip_anthropic_side_channels(payload)
        content = payload["messages"][0]["content"]
        self.assertIsInstance(content, list, "structured content must not be stringified")
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("1 document block omitted", content[0]["text"])
        self.assertEqual(content[1]["text"], "what does the contract say?")

    def test_clean_message_is_untouched(self):
        payload = {"messages": [{"role": "tool", "content": "plain"}]}
        _strip_anthropic_side_channels(payload)
        self.assertEqual(payload["messages"][0]["content"], "plain")


class TestFrozenPrefix(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_frozen_")
        self.addCleanup(__import__("shutil").rmtree, self._tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)
        os.environ.pop("TOKENSAFE_TOOL_LEDGER", None)
        from tokensafe import metrics as metrics_mod
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self._data_patch = patch("tokensafe.paths.resolve_data_dir", return_value=self._tmp)
        self._data_patch.start()
        self.addCleanup(self._data_patch.stop)

    def test_without_a_boundary_the_warm_cost_still_applies(self):
        _, stats = fold_tool_results(_messages(), record_metrics=False, cache_warm=True)
        self.assertIsNone(stats["frozen_from"])
        self.assertFalse(stats["cache_free_fold"])
        self.assertTrue(stats["roi"]["cache_warm"], "a warm prefix must be priced as warm")
        self.assertGreater(stats["roi"]["cache_break_cost"], 0.0)

    def test_boundary_lets_the_uncached_tail_fold(self):
        out, stats = fold_tool_results(_messages(), record_metrics=False, cache_warm=True, frozen_from=4)
        self.assertFalse(stats["deferred_roi"])
        self.assertTrue(stats["cache_free_fold"])
        self.assertFalse(stats["roi"]["cache_warm"], "a tail-only fold pays no cache break")
        self.assertEqual(stats["roi"]["cache_break_cost"], 0.0)
        self.assertEqual(stats["folded"], 1, "only the call at index 5 is past the boundary")
        by_id = {m.get("tool_call_id"): m for m in out if m.get("role") == "tool"}
        self.assertIn(FOLD_MARKER, by_id["call_old_cmd"]["content"])
        self.assertEqual(by_id["call_old_read"]["content"], _big_code(),
                         "the frozen prefix must stay byte-identical")

    def test_boundary_past_every_candidate_folds_nothing(self):
        _, stats = fold_tool_results(_messages(), record_metrics=False, cache_warm=True, frozen_from=6)
        self.assertEqual(stats["folded"], 0)
        self.assertEqual(stats["frozen_from"], 6)


if __name__ == "__main__":
    unittest.main()
