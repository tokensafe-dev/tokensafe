"""Wave B of the 2026-12-11 MCP audit: sessions, dedup and read coverage.

- `delete_range`/`move_range`/`rename_symbol`/`edit_file` used to inject
  `allow_unread_range: True` into their synthetic apply_edits payload, so a
  line the caller never received could be deleted.
- The delivered-pointer snapshot was keyed by `mcp:<client>`, shared by every
  window of that client, so a fresh conversation inherited pointers for files
  it had never read.
- A symbol read recorded no delivered window, so an edit of exactly those lines
  reported "0 of N delivered".
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp


class _Base(unittest.TestCase):
    def setUp(self):
        quota_ok = {"tier": "team", "max_tokens_monthly": 10_000_000, "is_quota_exceeded": False}
        for patcher in (
            patch.object(mcp.LicenseManager, "check_quota", return_value=quota_ok),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ws = tempfile.mkdtemp(prefix="ts_waveb_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        patcher = patch.object(mcp, "_workspace_root", return_value=self.ws)
        patcher.start()
        self.addCleanup(patcher.stop)
        mcp._LAST_READ_WINDOWS.clear()
        mcp._READ_SNAPSHOTS.clear()
        self.addCleanup(mcp._LAST_READ_WINDOWS.clear)
        self.addCleanup(mcp._READ_SNAPSHOTS.clear)

    def write(self, name, lines):
        path = os.path.join(self.ws, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("".join(f"{line}\n" for line in lines))
        return path

    def call(self, name, **args):
        payload = {"root": self.ws, "verify": "off"}
        payload.update(args)
        res = mcp.handle_tool_call(name, payload)
        text = "".join(
            part.get("text", "") for part in (res.get("content") or [])
            if isinstance(part, dict)
        )
        return res, text


class StructuralCoverageTest(_Base):
    def test_delete_range_refuses_lines_that_were_never_read(self):
        path = self.write("big.py", [f"value_{i} = {i}" for i in range(1, 201)])
        res, text = self.call("delete_range", path="big.py", start=150, end=155)
        self.assertTrue(res.get("isError"), text)
        self.assertIn("allow_unread_range", text)
        with open(path, encoding="utf-8") as handle:
            self.assertIn("value_150 = 150", handle.read())

    def test_delete_range_succeeds_after_the_range_was_read(self):
        path = self.write("big.py", [f"value_{i} = {i}" for i in range(1, 201)])
        mcp.handle_tool_call("smart_read_file", {"root": self.ws, "path": "big.py",
                                                 "start_line": 150, "end_line": 155})
        res, text = self.call("delete_range", path="big.py", start=150, end=155)
        self.assertFalse(res.get("isError"), text)
        with open(path, encoding="utf-8") as handle:
            self.assertNotIn("value_150 = 150", handle.read())

    def test_explicit_flag_still_allows_a_blind_edit(self):
        path = self.write("big.py", [f"value_{i} = {i}" for i in range(1, 201)])
        res, text = self.call("delete_range", path="big.py", start=150, end=155,
                              allow_unread_range=True)
        self.assertFalse(res.get("isError"), text)

    def test_edit_file_obeys_the_same_rule(self):
        path = self.write("big.py", [f"value_{i} = {i}" for i in range(1, 201)])
        res, text = self.call("edit_file", path="big.py",
                              hunks=[{"start_line": 150, "end_line": 150,
                                      "replacement": ["changed = True"]}])
        self.assertTrue(res.get("isError"), text)
        with open(path, encoding="utf-8") as handle:
            self.assertIn("value_150 = 150", handle.read())

    def test_a_tiny_file_needs_no_prior_read(self):
        path = self.write("small.md", ["alpha", "bravo", "charlie"])
        res, text = self.call("delete_range", path="small.md", start=2, end=2)
        self.assertFalse(res.get("isError"), text)
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "alpha\ncharlie\n")


class SymbolWindowTest(_Base):
    def test_a_symbol_read_marks_its_lines_as_delivered(self):
        lines = ["def helper():", "    return 1", ""]
        for i in range(1, 60):
            lines += [f"def fn_{i}():", f"    return {i}", ""]
        path = self.write("mod.py", lines)
        res = mcp.handle_tool_call("smart_read_file", {"root": self.ws, "path": "mod.py", "symbol": "fn_40"})
        self.assertFalse(res.get("isError"), res)
        covered, requested = mcp._slice_coverage(path, 1, len(lines))
        self.assertGreater(sum(hi - lo + 1 for lo, hi in covered), 0)
        covered_target, _ = mcp._slice_coverage(path, 121, 122)
        self.assertTrue(covered_target, "the symbol's own lines must count as delivered")


class DeliveredSessionKeyTest(unittest.TestCase):
    def test_a_bound_conversation_keys_the_snapshot(self):
        token = mcp._HOST_CONVERSATION.set(("sess_abc", True))
        self.addCleanup(mcp._HOST_CONVERSATION.reset, token)
        self.assertEqual(mcp._delivered_session_id(), "conv:sess_abc")

    def test_without_a_binding_the_client_key_is_used(self):
        token = mcp._HOST_CONVERSATION.set(("", False))
        self.addCleanup(mcp._HOST_CONVERSATION.reset, token)
        self.assertEqual(mcp._delivered_session_id(), mcp._mcp_session_id())


if __name__ == "__main__":
    unittest.main()
