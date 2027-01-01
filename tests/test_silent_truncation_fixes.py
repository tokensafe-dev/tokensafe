"""Rewrites and searches must not drop data without saying so."""
import os
import re
import tempfile
import unittest

from tokensafe.cache_normalizer import PromptCacheNormalizer
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.proxy_pkg.governor import _apply_effort_clamp
from tokensafe.scoped_search import ScopedSearch


class TestSilentTruncation(unittest.TestCase):
    def test_git_log_feeding_a_pipe_or_file_is_not_capped(self):
        for cmd in ("git log | grep fix", "git log --format=%H > h.txt"):
            with self.subTest(cmd=cmd):
                self.assertNotIn("-n 10", CommandSanitizer.sanitize(cmd)[0] or cmd)
        self.assertIn("-n 10", CommandSanitizer.sanitize("git log")[0])

    def test_search_names_the_large_files_it_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "big.py"), "w") as fh:
                fh.write("needle_x = 1\n" + "# pad\n" * 200_000)
            with open(os.path.join(tmp, "small.py"), "w") as fh:
                fh.write("needle_x = 2\n")
            res = ScopedSearch._text_search(
                "needle_x", tmp, "code", re.compile("needle_x"), True, False, False, 20, 5)
        self.assertEqual(res["coverage"]["skipped_large_files"], ["big.py"])
        self.assertFalse(res["coverage"]["complete"])
        self.assertIn("big.py", res["markdown"])

    def test_history_keeps_counters_the_user_wrote(self):
        text = "Assert turn_count=3 in test_loop"
        self.assertEqual(PromptCacheNormalizer._strip_history_volatile(text), text)
        self.assertNotIn("turn_count", PromptCacheNormalizer._strip_history_volatile("hi\nturn_count=3\nbye"))

    def test_output_limit_is_kept_after_a_tool_result(self):
        msgs = [{"role": "user", "content": "go"}, {"role": "tool", "content": "done"}]
        for provider in ("openai", "deepseek", "anthropic"):
            for gear in (0, 1, 2, 3):
                with self.subTest(provider=provider, gear=gear):
                    payload = {"model": "m", "max_tokens": 32000, "messages": msgs}
                    _apply_effort_clamp(payload, msgs, provider, gear)
                    self.assertEqual(payload["max_tokens"], 32000)


if __name__ == "__main__":
    unittest.main()
