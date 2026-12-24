import os
import tempfile
import unittest

from tokensafe.graph.explore import explore_codebase, extract_query_terms
from tokensafe.mcp import protocol
from tokensafe.mcp._shared import _LAST_READ_WINDOWS


class TestExplore(unittest.TestCase):
    def test_extract_query_terms_handles_identifiers_and_paths(self):
        terms = extract_query_terms("how does AuthService call save_session in src/auth.py")
        self.assertIn("AuthService", terms["symbols"])
        self.assertIn("save_session", terms["symbols"])
        self.assertIn("src/auth.py", terms["paths"])

    def test_explore_returns_numbered_source_and_call_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "billing.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def charge_card(amount):\n"
                    "    return amount * 100\n"
                )
            with open(os.path.join(tmp, "checkout.py"), "w", encoding="utf-8") as f:
                f.write(
                    "from billing import charge_card\n\n"
                    "def submit_order(total):\n"
                    "    return charge_card(total)\n"
                )

            res = explore_codebase(tmp, "submit_order charge_card", budget_bytes=8000)
            self.assertTrue(res["found"])
            self.assertIn("submit_order", res["text"])
            self.assertIn("charge_card", res["text"])
            self.assertIn("\t", res["text"])
            self.assertTrue(len(res["delivered_windows"]) >= 1)

            # MCP handler registers delivered read windows for follow-up apply_edits.
            mcp_res = protocol.handle_tool_call("explore", {"query": "submit_order", "root": tmp})
            self.assertFalse(mcp_res.get("isError"), mcp_res)
            self.assertIn("submit_order", mcp_res["content"][0]["text"])
            self.assertTrue(any("checkout.py" in k for k in _LAST_READ_WINDOWS))

    def test_explore_reports_dynamic_boundaries_when_disconnected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "runner.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def dispatch_action(obj, name):\n"
                    "    fn = getattr(obj, name)\n"
                    "    return fn()\n"
                )
            with open(os.path.join(tmp, "target.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def handle_save():\n"
                    "    return True\n"
                )
            res = explore_codebase(tmp, "dispatch_action handle_save")
            self.assertTrue(res["found"])
            self.assertTrue(len(res["dynamic_boundaries"]) >= 1)
            self.assertIn("Dynamic-dispatch boundaries", res["text"])


if __name__ == "__main__":
    unittest.main()
