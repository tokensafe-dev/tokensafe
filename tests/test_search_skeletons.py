"""Opt-in search skeletons: one call instead of search-then-read.

`include="skeleton"` appends the skeletons of the top hit files, keeps the hits
byte-identical, and records exactly what it delivered so the follow-up read is a
pointer hit rather than a second full turn.
"""

import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import mcp_server


class TestSearchSkeletons(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = self._tmp.name
        for name, body in (
            (
                "alpha.py",
                "def needle_alpha():\n    return 1\n\n"
                + "".join(f"def helper_{i}(value):\n    return value + {i}\n\n" for i in range(20)),
            ),
            ("beta.py", "def needle_beta():\n    return 3\n"),
        ):
            with open(os.path.join(self.repo, name), "w", encoding="utf-8") as handle:
                handle.write(body)
        self._saved = {key: os.environ.get(key) for key in ("TOKENSAFE_DATA_DIR",)}
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self._tmp.name, "data")
        mcp_server._IN_PROCESS_DELIVERED.clear()
        self._supports = mcp_server._client_supports_pointers
        mcp_server._client_supports_pointers = lambda: True
        self.addCleanup(self._restore)

    def _restore(self):
        mcp_server._client_supports_pointers = self._supports
        mcp_server._IN_PROCESS_DELIVERED.clear()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _search(self, **extra):
        args = {"query": "def needle_", "path": self.repo, "max_results": 5}
        args.update(extra)
        return mcp_server.handle_tool_call("scoped_search", args)["content"][0]["text"]

    def test_skeletons_are_opt_in(self):
        plain = self._search()
        self.assertNotIn("### Skeletons", plain)
        with_skel = self._search(include="skeleton")
        self.assertIn("### Skeletons", with_skel)

    def test_hits_are_preserved_verbatim(self):
        plain = self._search()
        with_skel = self._search(include="skeleton")
        hits_only = with_skel.split("### Skeletons for the top hit files")[0]
        self.assertEqual(hits_only.strip(), plain.strip())

    def test_skeleton_top_limits_the_files(self):
        one = self._search(include="skeleton", skeleton_top=1)
        self.assertEqual(one.count("\n#### "), 1)
        both = self._search(include="skeleton", skeleton_top=2)
        self.assertGreaterEqual(both.count("\n#### "), 1)

    def test_no_budget_for_skeletons_keeps_the_hits(self):
        plain = self._search()
        saved = mcp_server._RESPONSE_BUDGET_BYTES
        mcp_server._RESPONSE_BUDGET_BYTES = 40
        try:
            squeezed = self._search(include="skeleton")
        finally:
            mcp_server._RESPONSE_BUDGET_BYTES = saved
        self.assertNotIn("### Skeletons", squeezed)
        self.assertIn("needle_", squeezed)
        self.assertEqual(squeezed.strip(), plain.strip())

    def test_follow_up_read_is_a_pointer_hit(self):
        self._search(include="skeleton", skeleton_top=1)
        target = os.path.join(self.repo, "alpha.py")
        follow = mcp_server.handle_tool_call("smart_read_file", {"path": target})
        text = follow["content"][0]["text"]
        self.assertIn("Pointer Hit", text)
        self.assertLess(len(text.encode("utf-8")), 600)


if __name__ == "__main__":
    unittest.main()
