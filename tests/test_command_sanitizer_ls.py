import unittest

from tokensafe.command_sanitizer import CommandSanitizer


class TestLsLongListingsUntouched(unittest.TestCase):
    def test_ls_flags_are_not_rewritten(self):
        for command in ("ls -lh", "ls -la", "ls -l", "ls -lA src"):
            with self.subTest(command=command):
                new_cmd, _saved, _reason = CommandSanitizer.sanitize(command)
                self.assertIsNone(new_cmd)


if __name__ == "__main__":
    unittest.main()
