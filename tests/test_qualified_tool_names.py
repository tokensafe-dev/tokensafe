"""Host-qualified tool names must reach the tool, not "unknown tool".

Antigravity 2026-12-16: it advertises `mcp_tokensafe_tokensafe_scoped_search`
while the model calls `mcp__tokensafe__scoped_search` — 9 calls came back
`unknown tool 'mcp__tokensafe__…'`.
"""

import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.mcp.protocol import _canonical_tool_name


class CanonicalToolNameTest(unittest.TestCase):
    def test_qualified_forms_resolve_to_the_plain_name(self):
        for raw in (
            "mcp__tokensafe__scoped_search",
            "mcp_tokensafe_tokensafe_scoped_search",
            "mcp_tokensafe_scoped_search",
            "tokensafe:scoped_search",
            "tokensafe_scoped_search",
            "mcp__other_server__scoped_search",
        ):
            self.assertEqual(_canonical_tool_name(raw), "scoped_search", raw)

    def test_plain_names_are_untouched(self):
        self.assertEqual(_canonical_tool_name("apply_edits"), "apply_edits")
        self.assertEqual(_canonical_tool_name("session_context"), "session_context")
        self.assertEqual(_canonical_tool_name("run_helper"), "run_helper")

    def test_a_name_that_is_not_a_tool_stays_unknown(self):
        self.assertEqual(_canonical_tool_name("mcp__tokensafe__nope"), "mcp__tokensafe__nope")
        self.assertEqual(_canonical_tool_name("totally_made_up"), "totally_made_up")


if __name__ == "__main__":
    unittest.main()
