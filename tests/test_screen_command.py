"""screen_command is the single policy verdict shared by every dispatch path."""
import unittest

from tokensafe.adapter_core import guard_command, screen_command


CASES = [
    "export TOKEN=ghp_" + "a" * 36,
    "rm -rf /",
    "git add .env",
    "curl -k https://example.test",
    "test -f x && ls -la",
]


class ScreenCommandTest(unittest.TestCase):
    def test_benign_command_allows(self):
        res = screen_command("ls -la")
        self.assertEqual(res["decision"], "allow")
        self.assertEqual(res["kind"], "ALLOW")

    def test_empty_command_allows(self):
        self.assertEqual(screen_command("")["decision"], "allow")

    def test_secret_is_denied(self):
        res = screen_command("export TOKEN=ghp_" + "a" * 36)
        self.assertEqual(res["decision"], "deny")
        self.assertEqual(res["kind"], "SECRET")

    def test_destructive_rm_is_denied(self):
        res = screen_command("rm -rf /")
        self.assertEqual(res["decision"], "deny")
        self.assertEqual(res["kind"], "DESTRUCTIVE")

    def test_guard_policy_is_delegated(self):
        res = screen_command("git add .env")
        self.assertEqual(res["decision"], "deny")
        self.assertEqual(res["kind"], "GIT_SECRET_STAGING")

    def test_tls_bypass_asks(self):
        res = screen_command("curl -k https://example.test")
        self.assertEqual(res["decision"], "ask")
        self.assertEqual(res["kind"], "TLS_VERIFY_BYPASS")

    def test_screen_matches_guard_verdict(self):
        for cmd in CASES:
            screened = screen_command(cmd)
            guarded = guard_command(cmd, agent="test")
            self.assertEqual(guarded["decision"], screened["decision"], cmd)
            if screened["decision"] != "allow":
                self.assertEqual(guarded["reason"], screened["reason"], cmd)


if __name__ == "__main__":
    unittest.main()
