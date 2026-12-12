"""Duplicate tool names across MCP servers, and the schema rent priced in money."""

import os
import unittest
from unittest.mock import patch

from tokensafe.burn_monitor import (
    duplicate_tool_names,
    evaluate_burn_warnings,
    group_tool_schemas,
)


def _tools(*names):
    return [{"name": name, "description": "d", "inputSchema": {"type": "object"}} for name in names]


class DuplicateToolNamesTest(unittest.TestCase):
    def test_one_tool_under_two_servers_is_reported(self):
        grouped = group_tool_schemas(_tools("mcp__alpha__search", "mcp__beta__search"))
        self.assertEqual(duplicate_tool_names(grouped), {"search": ["alpha", "beta"]})

    def test_a_host_tool_sharing_a_name_is_not_a_duplicate(self):
        # The host's own `search` is not disableable, so it is not a routing
        # decision; only two servers competing for one name are.
        grouped = group_tool_schemas(_tools("search", "mcp__alpha__search"))
        self.assertEqual(duplicate_tool_names(grouped), {})

    def test_a_single_owner_is_not_a_duplicate(self):
        grouped = group_tool_schemas(_tools("mcp__alpha__search", "mcp__alpha__read"))
        self.assertEqual(duplicate_tool_names(grouped), {})

    def test_the_warning_names_the_tool_and_its_owners(self):
        snapshot = {
            "tool_schema_by_server": {
                "alpha": {"tools": 1, "tokens": 9000, "names": ["search"]},
                "beta": {"tools": 1, "tokens": 9000, "names": ["search"]},
            },
        }
        messages = {item["code"]: item["message"] for item in evaluate_burn_warnings(snapshot)}
        self.assertIn("duplicate_tool_names", messages)
        self.assertIn("`search` (alpha + beta)", messages["duplicate_tool_names"])


class SchemaMoneyTest(unittest.TestCase):
    def _snapshot(self, tokens, model):
        return {
            "tool_schema_tokens": tokens,
            "model": model,
            "tool_schema_by_server": {"tokensafe": {"tools": 12, "tokens": tokens}},
        }

    def _messages(self, snapshot):
        return {item["code"]: item["message"] for item in evaluate_burn_warnings(snapshot)}

    def test_the_trigger_is_money_not_tokens(self):
        # 20,000 tokens on deepseek-chat is ~$1.40 per 1,000 calls at the cache
        # price: over the $0.50 limit, so the warning fires and names the money.
        messages = self._messages(self._snapshot(20000, "deepseek-chat"))
        self.assertIn("tool_schema_bloat", messages)
        self.assertIn("per 1,000 model calls", messages["tool_schema_bloat"])
        self.assertIn("limit $0.50", messages["tool_schema_bloat"])

    def test_a_cheap_schema_on_a_cheap_model_is_silent(self):
        # ~$0.28 per 1,000 calls: the same 4,000 tokens cost less than the limit.
        messages = self._messages(self._snapshot(4000, "deepseek-chat"))
        self.assertNotIn("tool_schema_bloat", messages)

    def test_an_expensive_model_warns_on_the_same_schema(self):
        # The same 4,000 tokens are ~$1.20 per 1,000 calls on claude-sonnet.
        messages = self._messages(self._snapshot(4000, "claude-sonnet"))
        self.assertIn("tool_schema_bloat", messages)
        self.assertIn("$1.20", messages["tool_schema_bloat"])

    def test_an_unpriced_model_falls_back_to_the_token_floor(self):
        messages = self._messages(self._snapshot(20000, "some-unlisted-model"))
        self.assertIn("tool_schema_bloat", messages)
        self.assertIn("no published price", messages["tool_schema_bloat"])
        self.assertNotIn("per 1,000 model calls", messages["tool_schema_bloat"])

    def test_a_small_schema_on_an_unpriced_model_is_silent(self):
        messages = self._messages(self._snapshot(4000, "some-unlisted-model"))
        self.assertNotIn("tool_schema_bloat", messages)

    def test_the_money_threshold_is_configurable(self):
        with patch.dict(os.environ, {"TOKENSAFE_TOOL_SCHEMA_MIN_USD": "5"}):
            messages = self._messages(self._snapshot(20000, "deepseek-chat"))
        self.assertNotIn("tool_schema_bloat", messages)

if __name__ == "__main__":
    unittest.main()
