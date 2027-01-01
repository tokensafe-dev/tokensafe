"""Tests for v5.26.0 Phase 4: Multi-Provider Prompt Cache Hardening."""
import unittest
from unittest.mock import patch

from tokensafe.cache_normalizer import PromptCacheNormalizer


class Phase4CacheHardeningTests(unittest.TestCase):
    def test_history_volatile_stripped_outside_code_fences_only(self):
        hist_user = (
            "The current local time is: 2026-12-25T23:00:00+01:00\n"
            "Conversation ID: 12345678-1234-1234-1234-1234567890ab\n"
            "turn_count=4\n"
            "```python\n"
            "# Keep verbatim inside code block:\n"
            "s = 'The current local time is: 2026-12-25T23:00:00'\n"
            "```\n"
            "Please fix the auth timeout."
        )
        tail_user = "The current local time is: 2026-12-25T23:05:00+01:00\nNow check tests."
        msgs = [
            {"role": "system", "content": "You are an agent."},
            {"role": "user", "content": hist_user},
            {"role": "assistant", "content": "Looking."},
            {"role": "user", "content": tail_user},
        ]
        norm, _meta = PromptCacheNormalizer.normalize_messages(msgs, provider="deepseek", inject_cache_control=False)
        # Historical user message cleaned outside code fences
        self.assertNotIn("2026-12-25T23:00:00+01:00", norm[1]["content"])
        self.assertNotIn("12345678-1234-1234-1234-1234567890ab", norm[1]["content"])
        self.assertNotIn("turn_count=4", norm[1]["content"])
        # Code block preserved verbatim
        self.assertIn("s = 'The current local time is: 2026-12-25T23:00:00'", norm[1]["content"])
        # Active tail user message untouched
        self.assertIn("2026-12-25T23:05:00+01:00", norm[3]["content"])

    def test_anthropic_1h_ttl_and_fourth_frozen_from_breakpoint(self):
        big_sys = "System instructions. " * 400
        tools = [{"name": "read_file", "description": "Read a file", "input_schema": {"type": "object", "properties": {}}}]
        msgs = [
            {"role": "system", "content": big_sys},
            {"role": "user", "content": "Turn 1 " + ("x " * 300)},
            {"role": "assistant", "content": "Reply 1 " + ("y " * 300)},
            {"role": "user", "content": "Turn 2 " + ("z " * 300)},
            {"role": "assistant", "content": "Reply 2"},
            {"role": "user", "content": "Turn 3"},
        ]
        norm, meta = PromptCacheNormalizer.normalize_messages(
            msgs,
            provider="anthropic",
            inject_cache_control=True,
            tools=tools,
            frozen_from=3,
            cache_ttl="1h",
        )
        self.assertTrue(meta["cache_control_injected"])
        self.assertEqual(meta["breakpoints_injected"], 4)
        self.assertEqual(meta["normalized_tools"][-1]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        self.assertEqual(norm[0]["content"][-1]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        # 4th anchor at frozen_from - 1 == index 2
        self.assertEqual(norm[2]["content"][-1]["cache_control"], {"type": "ephemeral"})
        # The newest message is written to the cache now, for the next turn to read
        self.assertEqual(norm[5]["content"][-1]["cache_control"], {"type": "ephemeral"})

    def test_anthropic_default_5m_ttl_has_no_ttl_key(self):
        big_sys = "System instructions. " * 400
        tools = [{"name": "read_file", "description": "Read", "input_schema": {"type": "object", "properties": {}}}]
        msgs = [{"role": "system", "content": big_sys}, {"role": "user", "content": "hi"}]
        norm, meta = PromptCacheNormalizer.normalize_messages(
            msgs, provider="anthropic", inject_cache_control=True, tools=tools, cache_ttl="5m"
        )
        self.assertEqual(meta["normalized_tools"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(norm[0]["content"][-1]["cache_control"], {"type": "ephemeral"})


if __name__ == "__main__":
    unittest.main()
