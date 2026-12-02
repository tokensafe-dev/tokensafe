import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tokensafe.stash import retrieve_block, retrieve_block_page, stash_block


class _StashDataCase(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.mkdtemp(prefix="ts_stash_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = {"TOKENSAFE_DATA_DIR": self.data}
        self._old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

class StashPagingTest(_StashDataCase):
    def test_unpaged_restore_is_byte_exact(self):
        content = "one\ntwo\nthree\nfour\n"
        hash8, _marker = stash_block(content)
        page, total_lines, total_chars = retrieve_block_page(hash8)
        self.assertEqual(page, content)
        self.assertEqual(page, retrieve_block(hash8))
        self.assertEqual(total_lines, 4)
        self.assertEqual(total_chars, len(content))

    def test_offset_and_limit_return_the_requested_lines(self):
        content = "\n".join(f"line-{i}" for i in range(1, 11)) + "\n"
        hash8, _ = stash_block(content)
        page, total_lines, _ = retrieve_block_page(hash8, offset=3, limit=2)
        self.assertEqual(page, "line-4\nline-5\n")
        self.assertEqual(total_lines, 10)

    def test_offset_without_limit_returns_the_tail(self):
        content = "\n".join(f"line-{i}" for i in range(1, 6))
        hash8, _ = stash_block(content)
        page, total_lines, _ = retrieve_block_page(hash8, offset=3)
        self.assertEqual(page, "line-4\nline-5")
        self.assertEqual(total_lines, 5)

    def test_offset_past_the_end_is_empty_not_an_error(self):
        hash8, _ = stash_block("only\ntwo\n")
        page, total_lines, _ = retrieve_block_page(hash8, offset=50)
        self.assertEqual(page, "")
        self.assertEqual(total_lines, 2)

    def test_invalid_paging_values_are_normalised(self):
        hash8, _ = stash_block("a\nb\nc\n")
        page, _total, _ = retrieve_block_page(hash8, offset=-5, limit=0)
        self.assertEqual(page, "a\n")

    def test_a_large_block_round_trips_and_pages_exactly(self):
        # ~170 KB: well past the 8.8 KB wire chunk the proxy folds at, so this
        # is the regression for "expansion is silently truncated".
        content = "".join(f"line-{i:05d} " + "z" * 60 + "\n" for i in range(2500))
        self.assertGreater(len(content), 160_000)
        hash8, _ = stash_block(content)
        self.assertEqual(retrieve_block(hash8), content)

        rebuilt = []
        offset = 0
        total = None
        while True:
            page, total, _chars = retrieve_block_page(hash8, offset=offset, limit=500)
            if not page:
                break
            rebuilt.append(page)
            offset += 500
            if total is not None and offset >= total:
                break
        self.assertEqual("".join(rebuilt), content)
        self.assertEqual("".join(rebuilt), retrieve_block(hash8))

    def test_missing_reference_still_reports_missing(self):
        page, total_lines, total_chars = retrieve_block_page("deadbeef", offset=2, limit=2)
        self.assertIsNone(page)
        self.assertEqual((total_lines, total_chars), (0, 0))


class ExpandRefCliPagingTest(_StashDataCase):
    def test_cli_pages_a_stashed_block(self):
        data = os.environ["TOKENSAFE_DATA_DIR"]
        content = "\n".join(f"row-{i}" for i in range(1, 7)) + "\n"
        hash8, _ = stash_block(content)
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, TOKENSAFE_DATA_DIR=data)
        proc = subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "expand-ref", hash8, "--offset", "2", "--limit", "2"],
            cwd=repo_root, capture_output=True, text=True, timeout=120, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "row-3\nrow-4\n")
        self.assertIn("lines 3-4 of 6", proc.stderr)


if __name__ == "__main__":
    unittest.main()
