"""The proxy must understand both request shapes the hosts actually send.

Two stages silently did nothing for Anthropic-shaped clients (Claude Code,
ZCode): the workspace brief looked for a `system` role in `messages` (Anthropic
keeps it in a top-level field) and ingress staging only accepted string content
(Anthropic sends a block list). Both are pure functions here so the shapes can
be tested without a server.
"""

import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import proxy as proxy_mod
from tokensafe.tool_pruner import apply_subset


class TestSystemContextInjection(unittest.TestCase):
    def _build(self, marker="[TokenSafe Architecture test]"):
        return lambda existing: [] if marker in existing else [marker]

    def test_openai_shape_prepends_to_the_first_system_message(self):
        messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "hi"}]
        payload = {"messages": messages}
        self.assertTrue(proxy_mod.prepend_system_context(payload, messages, self._build()))
        self.assertTrue(messages[0]["content"].startswith("[TokenSafe Architecture test]"))
        self.assertTrue(messages[0]["content"].endswith("rules"))

    def test_anthropic_string_system_is_prepended(self):
        messages = [{"role": "user", "content": "hi"}]
        payload = {"system": "you are an agent", "messages": messages}
        self.assertTrue(proxy_mod.prepend_system_context(payload, messages, self._build()))
        self.assertTrue(payload["system"].startswith("[TokenSafe Architecture test]"))
        self.assertIn("you are an agent", payload["system"])

    def test_anthropic_block_list_system_gets_a_leading_text_block(self):
        original = [{"type": "text", "text": "system rules", "cache_control": {"type": "ephemeral"}}]
        messages = [{"role": "user", "content": "hi"}]
        payload = {"system": original, "messages": messages}
        self.assertTrue(proxy_mod.prepend_system_context(payload, messages, self._build()))
        self.assertEqual(payload["system"][0]["type"], "text")
        self.assertIn("[TokenSafe Architecture test]", payload["system"][0]["text"])
        # The host's own blocks and their cache_control stay untouched after ours.
        self.assertEqual(payload["system"][1], original[0])

    def test_a_marker_already_present_makes_it_idempotent(self):
        messages = [{"role": "user", "content": "hi"}]
        payload = {"system": "[TokenSafe Architecture test] already", "messages": messages}
        proxy_mod.prepend_system_context(payload, messages, self._build())
        self.assertEqual(payload["system"], "[TokenSafe Architecture test] already")

    def test_a_request_without_a_system_prompt_gets_one(self):
        # Deliberate: the proxy creates the system prompt when the host sends
        # none, so a bare chat still learns the workspace verdict instead of
        # silently running without it.
        messages = [{"role": "user", "content": "hi"}]
        payload = {"messages": messages}
        self.assertTrue(proxy_mod.prepend_system_context(payload, messages, self._build()))
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("[TokenSafe Architecture test]", messages[0]["content"])
        self.assertEqual(messages[1]["content"], "hi")


class TestUserPromptUnwrap(unittest.TestCase):
    def test_a_string_prompt_is_returned_with_a_setter(self):
        message = {"role": "user", "content": "long prompt"}
        text, setter = proxy_mod.unwrap_user_prompt(message)
        self.assertEqual(text, "long prompt")
        setter("staged")
        self.assertEqual(message["content"], "staged")

    def test_a_block_list_replaces_only_the_text_block(self):
        message = {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "raw"},
            {"type": "text", "text": "long prompt"},
        ]}
        text, setter = proxy_mod.unwrap_user_prompt(message)
        self.assertEqual(text, "long prompt")
        setter("staged")
        self.assertEqual(message["content"][0]["type"], "tool_result")
        self.assertEqual(message["content"][0]["content"], "raw")
        self.assertEqual(message["content"][1]["text"], "staged")

    def test_a_message_without_text_is_skipped(self):
        self.assertEqual(proxy_mod.unwrap_user_prompt({"role": "user", "content": [
            {"type": "tool_result", "content": "x"}]}), ("", None))
        self.assertEqual(proxy_mod.unwrap_user_prompt({"role": "user"}), ("", None))
        self.assertEqual(proxy_mod.unwrap_user_prompt(None), ("", None))

    def test_a_synthetic_only_text_block_is_skipped(self):
        message = {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
            {"type": "text", "text": "<system-reminder>\nTodoWrite reminder\n</system-reminder>"},
        ]}
        self.assertEqual(proxy_mod.unwrap_user_prompt(message), ("", None))

    def test_a_block_list_skips_synthetic_block_and_picks_user_block(self):
        reminder = "<system-reminder>\nUserPromptSubmit hook additional context\n</system-reminder>"
        message = {"role": "user", "content": [
            {"type": "text", "text": reminder},
            {"type": "text", "text": "actual user prompt"},
        ]}
        text, setter = proxy_mod.unwrap_user_prompt(message)
        self.assertEqual(text, "actual user prompt")
        setter("compacted")
        self.assertEqual(message["content"][0]["text"], reminder)
        self.assertEqual(message["content"][1]["text"], "compacted")
class TestPruningKeepsOurTools(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("TOKENSAFE_TOOL_PRUNING")
        os.environ["TOKENSAFE_TOOL_PRUNING"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._data = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp.name

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("TOKENSAFE_TOOL_PRUNING", None)
        else:
            os.environ["TOKENSAFE_TOOL_PRUNING"] = self._saved
        if self._data is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._data

    def test_the_surface_survives_a_prune_of_a_larger_pool(self):
        ours = ["session_context", "apply_edits", "scoped_search", "repo_map", "oumv",
                "smart_read_file", "run_helper", "review_gatekeeper", "edit_file",
                "delete_range", "move_range", "rename_symbol"]
        tools = ([{"name": n, "description": "tokensafe", "input_schema": {}} for n in ours]
                 + [{"name": f"foreign_{i}", "description": "unrelated", "input_schema": {}}
                    for i in range(30)])
        pruned, meta = apply_subset(
            tools, [{"role": "user", "content": "fix the bug in money.py"}], "model")
        names = {t["name"] for t in pruned}
        self.assertTrue(meta.get("applied"), meta)
        self.assertTrue(set(ours).issubset(names), sorted(set(ours) - names))
        self.assertLess(len(names), len(tools))

    def test_prefixed_and_legacy_names_are_kept_too(self):
        tools = ([{"name": n, "description": "t", "input_schema": {}} for n in
                  ("mcp__tokensafe__apply_edits", "oumv_verify", "tokensafe_tests")]
                 + [{"name": f"foreign_{i}", "description": "x", "input_schema": {}} for i in range(30)])
        pruned, meta = apply_subset(tools, [{"role": "user", "content": "go"}], "m")
        names = {t["name"] for t in pruned}
        self.assertIn("mcp__tokensafe__apply_edits", names)
        self.assertIn("oumv_verify", names)
        self.assertIn("tokensafe_tests", names)


if __name__ == "__main__":
    unittest.main()
