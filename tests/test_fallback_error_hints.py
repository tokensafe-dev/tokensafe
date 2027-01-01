"""`_fallback_error` advice must fit the reason, not repeat one generic line.

A 6.5 s timeout answered "Try an alternative approach instead of repeating this
exact call ... fall back to standard 'read_file'" — advice for a wrong query,
not for a call that was cut at its deadline (Antigravity 2026-12-15/16).
"""

import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.mcp._shared import _fallback_error


def _text(result):
    return result["content"][0]["text"]


class FallbackErrorHintsTest(unittest.TestCase):
    def test_timeout_on_search_names_the_deadline_and_a_lever(self):
        text = _text(_fallback_error("scoped_search", "execution exceeded 6.5s timeout"))
        self.assertIn("deadline", text)
        self.assertIn("nothing was changed", text)
        self.assertIn("narrow", text.lower())
        self.assertNotIn("Try an alternative approach instead of repeating", text)

    def test_timeout_on_an_edit_warns_the_edit_may_be_on_disk(self):
        text = _text(_fallback_error("apply_edits", "execution exceeded 30.0s timeout"))
        self.assertIn("may already be on disk", text)
        self.assertIn("verify='off'", text)

    def test_unknown_tool_points_at_tools_list(self):
        text = _text(_fallback_error("nope_tool", "unknown tool 'nope_tool'"))
        self.assertIn("this server's tool list", text)

    def test_empty_result_is_its_own_advice(self):
        text = _text(_fallback_error("scoped_search", "empty result returned"))
        self.assertIn("retry once", text)

    def test_other_errors_keep_the_generic_advice(self):
        text = _text(_fallback_error("repo_map", "something odd happened"))
        self.assertIn("Try an alternative approach", text)

    def test_ssrf_advice_is_unchanged(self):
        text = _text(_fallback_error("read_web_page", "unsafe or internal URL"))
        self.assertIn("SSRF guard", text)


if __name__ == "__main__":
    unittest.main()
