"""A requested line range is paged from the top, never folded in the middle, and
a large expand comes back as pages (v5.8.0).

In the 2026-12-04 Antigravity transcripts 51 ranged reads came back as 20 head
+ 15 tail lines, and 15 of 28 expands were cut in the middle by the host.
"""
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import tokensafe.mcp_server as mcp
from tokensafe.stash import stash_block


def _line(index):
    return f"func handler{index:03d}(w http.ResponseWriter, r *http.Request) {{ serve(w, {index}) }}"


class RangePageTest(unittest.TestCase):
    def setUp(self):
        # The quota verdict comes from the machine's cloud ledger; these cases are
        # about paging, so the verdict is stubbed (see test_read_slice_dedupe).
        quota_ok = {"tier": "team", "max_tokens_monthly": 10_000_000, "is_quota_exceeded": False}
        for patcher in (
            patch.object(mcp.LicenseManager, "check_quota", return_value=quota_ok),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        self.ws = tempfile.mkdtemp(prefix="tokensafe_page_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.path = os.path.join(self.ws, "routes.go")
        with open(self.path, "w", encoding="utf-8") as handle:
            for index in range(1, 601):
                handle.write(_line(index) + "\n")
        patcher = patch.object(mcp, "_workspace_root", return_value=self.ws)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stash = os.path.join(self.ws, "stash")
        os.makedirs(self.stash)
        patcher = patch("tokensafe.stash.get_stash_dir", return_value=self.stash)
        patcher.start()
        self.addCleanup(patcher.stop)
        mcp._LAST_READ_WINDOWS.clear()
        mcp._READ_SNAPSHOTS.clear()
        self.addCleanup(mcp._LAST_READ_WINDOWS.clear)
        self.addCleanup(mcp._READ_SNAPSHOTS.clear)

    def _read(self, start, end):
        res = mcp.handle_tool_call(
            "smart_read_file", {"path": self.path, "start_line": start, "end_line": end}
        )
        self.assertNotIn("isError", res, res)
        return res["content"][0]["text"]

    @staticmethod
    def _numbers(text):
        return [
            int(line.split("func handler")[1][:3])
            for line in text.splitlines()
            if line.startswith("func handler")
        ]

    @staticmethod
    def _last_line_of(text):
        return int(text.split("\n", 1)[0].split(" lines ")[1].split(" ")[0].split("-")[1])

    def test_a_wide_range_is_filled_from_the_top_and_cut_at_the_end(self):
        text = self._read(1, 600)
        self.assertLessEqual(mcp._wire_bytes(text), mcp._RESPONSE_BUDGET_BYTES)
        last = self._last_line_of(text)
        # The budget holds ~110 of these 73-char lines; the old fold delivered 35.
        self.assertGreaterEqual(last, 90)
        numbers = self._numbers(text)
        self.assertEqual(numbers, list(range(1, last + 1)))
        self.assertIn(f"re-read with start_line={last + 1}, end_line=600", text)

    def test_continuation_stashes_the_omitted_tail_for_expand(self):
        text = self._read(1, 600)
        last = self._last_line_of(text)
        self.assertIn('run_helper(action="expand", hash="', text)
        hash8 = text.split('hash="', 1)[1].split('"', 1)[0]
        from tokensafe.stash import retrieve_block
        stashed = retrieve_block(hash8)
        self.assertIsNotNone(stashed)
        self.assertIn(f"func handler{last + 1:03d}", stashed)
        self.assertIn("func handler600", stashed)

    def test_following_the_continuation_reads_the_rest_in_order(self):
        first = self._read(1, 600)
        last = self._last_line_of(first)
        numbers = self._numbers(first)
        for _ in range(10):
            if "not delivered" not in first:
                break
            first = self._read(last + 1, 600)
            self.assertTrue(first.startswith(f"// [TOCP Raw Slice: lines {last + 1}-"), first[:80])
            last = self._last_line_of(first)
            numbers.extend(self._numbers(first))
        self.assertNotIn("not delivered", first)
        self.assertEqual(numbers, list(range(1, 601)))

    def test_only_the_delivered_lines_count_as_read(self):
        last = self._last_line_of(self._read(1, 600))
        windows = mcp._LAST_READ_WINDOWS[mcp._window_key(self.path)]
        self.assertEqual([tuple(window) for window in windows], [(1, last)])

    def test_a_range_that_fits_is_returned_untouched(self):
        text = self._read(10, 40)
        self.assertTrue(text.startswith("// [TOCP Raw Slice: lines 10-40 of routes.go]\n"))
        self.assertNotIn("response budget", text)
        self.assertEqual(self._numbers(text), list(range(10, 41)))

    def test_an_inverted_range_is_auto_swapped_with_a_note(self):
        res = mcp.handle_tool_call("smart_read_file", {"path": self.path, "start_line": 200, "end_line": 100})
        self.assertFalse(res.get("isError"), res)
        text = res["content"][0]["text"]
        self.assertIn("auto-swapped reversed start_line/end_line", text)
        self.assertIn("got 200..100; reading 100..200", text)
        self.assertTrue(text.splitlines()[1].startswith(
            "// [TOCP Raw Slice: lines 100-200 of routes.go]"))
        self.assertEqual(self._numbers(text), list(range(100, 201)))

    def test_a_range_from_the_middle_pages_forward(self):
        text = self._read(250, 900)  # end beyond EOF is clamped by the reader
        first = 250
        last = self._last_line_of(text)
        self.assertEqual(self._numbers(text), list(range(first, last + 1)))
        self.assertIn(f"re-read with start_line={last + 1}, end_line=600", text)

    def test_a_mid_file_page_stashes_exactly_the_omitted_tail(self):
        text = self._read(250, 600)
        last = self._last_line_of(text)
        self.assertIn('run_helper(action="expand", hash="', text)
        hash8 = text.split('hash="', 1)[1].split('"', 1)[0]
        from tokensafe.stash import retrieve_block
        stashed = retrieve_block(hash8)
        self.assertIsNotNone(stashed)
        self.assertTrue(stashed.startswith(f'func handler{last + 1:03d}('), stashed[:80])
        self.assertTrue(stashed.rstrip().endswith('serve(w, 600) }'), stashed[-80:])

    def test_gap_lines_are_remembered(self):
        first = self._read(1, 600)
        last = self._last_line_of(first)
        gap = self._read(1, last + 20)
        self.assertIn("returning only the uncovered lines", gap)
        self.assertEqual(self._numbers(gap), list(range(last + 1, last + 21)))
        # The gap response is a delivery too: the merged window now covers the
        # whole request, so an immediate repeat is a pure pointer.
        repeat = self._read(1, last + 20)
        self.assertIn("were already delivered", repeat)
        covered, requested = mcp._slice_coverage(self.path, 1, last + 20)
        self.assertEqual(sum(hi - lo + 1 for lo, hi in covered), requested)

    def test_a_truncated_range_is_never_a_pure_pointer(self):
        first = self._read(1, 600)
        last = self._last_line_of(first)
        # 1..last+20 is >80% covered but not fully: it must return the 20-line
        # gap, never "lines 1-last+20 were already delivered" (the paidz replay
        # got exactly that pointer for 750-760 after paging stopped at 749).
        text = self._read(1, last + 20)
        self.assertNotIn("were already delivered this session", text)
        self.assertIn("returning only the uncovered lines", text)

    def test_the_fold_keeps_the_order_of_a_raw_slice(self):
        # Safety net for a slice that still reaches the fold oversized.
        big = "// [TOCP Raw Slice: lines 1-600 of routes.go]\n" + "".join(_line(i) + "\n" for i in range(1, 601))
        folded = mcp._fold_text_for_guard(big, mcp._RESPONSE_BUDGET_BYTES, "smart_read_file", {})
        self.assertLessEqual(mcp._wire_bytes(folded), mcp._RESPONSE_BUDGET_BYTES)
        self.assertTrue(folded.startswith("// [TOCP Raw Slice: lines 1-600 of routes.go]\n"))
        numbers = self._numbers(folded)
        self.assertGreater(len(numbers), 35)
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)))
        self.assertIn("lines folded by TokenSafe Zero-Spill Guard", folded)

    def test_a_large_whole_file_raw_read_pages_with_a_continuation(self):
        body = os.path.join(self.ws, "notes.txt")
        with open(body, "w", encoding="utf-8") as handle:
            for index in range(1, 401):
                handle.write(f"line {index:04d} " + "y" * 60 + "\n")
        res = mcp.handle_tool_call("smart_read_file", {"path": body})
        self.assertNotIn("isError", res, res)
        text = res["content"][0]["text"]
        self.assertLessEqual(mcp._wire_bytes(text), mcp._RESPONSE_BUDGET_BYTES)
        self.assertTrue(text.startswith("// [TOCP Raw Slice: lines 1-"), text[:80])
        self.assertIn("re-read with start_line=", text)
        first_last = int(text.split("\n", 1)[0].split(" lines 1-")[1].split(" ")[0])
        self.assertGreater(first_last, 10)
        self.assertLess(first_last, 400)


class ExpandPageTest(unittest.TestCase):
    BLOCK = "".join(f"line {i:05d} " + "x" * 60 + "\n" for i in range(600))

    def setUp(self):
        self.stash = tempfile.mkdtemp(prefix="tokensafe_expand_")
        self.addCleanup(shutil.rmtree, self.stash, ignore_errors=True)
        patcher = patch("tokensafe.stash.get_stash_dir", return_value=self.stash)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.hash8, _marker = stash_block(self.BLOCK, source="test")

    def _expand(self, **args):
        res = mcp.handle_tool_call("expand_ref", {"hash": self.hash8, **args})
        self.assertNotIn("isError", res, res)
        return res["content"][0]["text"]

    def test_a_large_expand_is_paged_and_never_exceeds_the_budget(self):
        text = self._expand()
        self.assertLessEqual(mcp._wire_bytes(text), mcp._expand_page_bytes())
        match = re.search(
            r"\[TokenSafe: lines 1-(\d+) of 600 \(hash " + re.escape(self.hash8) + r"\) — next page: "
            r"run_helper\(action=\"expand\", hash=\"" + re.escape(self.hash8) + r"\", offset=(\d+)\)\]$", text)
        self.assertIsNotNone(match, text[-160:])
        self.assertEqual(match.group(1), match.group(2))
        self.assertLess(int(match.group(1)), 600)

    def test_following_the_offsets_restores_the_block(self):
        parts = []
        offset = 0
        for _ in range(50):
            text = self._expand(offset=offset)
            body, _, footer = text.rpartition("\n[TokenSafe: lines ")
            parts.append(body)
            if "next page:" not in footer:
                break
            offset = int(re.search(r"offset=(\d+)", footer).group(1))
        self.assertEqual("".join(parts), self.BLOCK)
        self.assertTrue(footer.endswith("of 600]"), footer)

    def test_a_block_that_fits_is_restored_byte_exact(self):
        for block in ("alpha\nbeta\n", "alpha\nbeta", "\n", "a\n\n"):
            with self.subTest(block=block):
                hash8, _marker = stash_block(block, source="test")
                self.assertEqual(mcp.handle_tool_call("expand_ref", {"hash": hash8})["content"][0]["text"], block)

    def test_an_explicit_limit_above_the_page_is_reduced(self):
        text = self._expand(limit=5000)
        self.assertLessEqual(mcp._wire_bytes(text), mcp._expand_page_bytes())
        self.assertIn("next page:", text)

    def test_a_small_explicit_limit_is_honoured_as_before(self):
        text = self._expand(limit=5)
        self.assertTrue(text.endswith(
            f"[TokenSafe: lines 1-5 of 600 (hash {self.hash8}) — next page: "
            f"run_helper(action=\"expand\", hash=\"{self.hash8}\", offset=5)]"))
        self.assertEqual(text.count("\n"), 5 + 1)

    def test_run_helper_expand_pages_the_same_way(self):
        res = mcp.handle_tool_call("run_helper", {"action": "expand", "hash": self.hash8})
        self.assertLessEqual(mcp._wire_bytes(res["content"][0]["text"]), mcp._expand_page_bytes())
        self.assertIn("next page: run_helper(action=\"expand\", hash=\"" + self.hash8, res["content"][0]["text"])

    def test_past_end_offset_says_it_is_a_zero_based_line_number(self):
        text = self._expand(offset=600)
        self.assertIn("offset 600 is past the end (600 lines)", text)
        self.assertIn("0-based line number (0-599)", text)

    def test_query_returns_only_matching_lines_with_their_line_numbers(self):
        text = self._expand(query="line 00042")
        self.assertIn("43: line 00042", text)
        self.assertNotIn("line 00041", text)
        self.assertIn("1 of 600 lines match 'line 00042'", text)

    def test_query_with_no_match_says_so(self):
        text = self._expand(query="nope-not-there")
        self.assertIn("no line of", text)
        self.assertIn("600 lines in the block", text)

    def test_query_matches_are_paged_by_offset(self):
        text = self._expand(query="line 000", limit=2)
        self.assertIn("matches 1-2; more: run_helper(action=\"expand\"", text)
        self.assertIn("offset=2", text)

    def test_a_missing_reference_is_still_an_error(self):
        res = mcp.handle_tool_call("expand_ref", {"hash": "deadbeef"})
        self.assertTrue(res.get("isError"))
        self.assertIn("not found or expired", res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
