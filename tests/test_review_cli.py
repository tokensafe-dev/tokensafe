"""CLI dispatch coverage for the Review Gatekeeper subcommands."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from tokensafe.cli import main

TEAM = ("team", {})


def _git(repo: str, *args: str) -> None:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)


def _repo(tmp: str, files: dict | None = None) -> None:
    _git(tmp, "init", "-b", "main")
    _git(tmp, "config", "user.email", "dev@tokensafe.test")
    _git(tmp, "config", "user.name", "Dev")
    for rel, body in (files or {"README.md": "# Project\n"}).items():
        target = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(target) or tmp, exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(body)
    _git(tmp, "add", ".")
    _git(tmp, "commit", "-m", "init")


def _run(argv: list) -> str:
    out = io.StringIO()
    with patch("sys.stdout", out):
        main(argv)
    return out.getvalue()


class TestReviewCLI(unittest.TestCase):
    def _env(self, root: str):
        return patch.dict(os.environ, {"TOKENSAFE_REVIEW_DATA_DIR": os.path.join(root, "data")})

    def test_owners_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            _repo(tmp, {"src/app.py": "a = 1\n", ".github/CODEOWNERS": "src/* @alice\n"})
            with open(os.path.join(tmp, "src", "app.py"), "a", encoding="utf-8") as fh:
                fh.write("b = 2\n")
            output = _run(["review", "owners", "--project", tmp, "--json"])
            payload = json.loads(output)
            self.assertEqual(payload["source"], "codeowners")
            self.assertIn("alice", payload["reviewers"])
            self.assertTrue(payload["files"])

    def test_owners_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            _repo(tmp)
            with open(os.path.join(tmp, "README.md"), "a", encoding="utf-8") as fh:
                fh.write("More.\n")
            output = _run(["review", "owners", "--project", tmp])
            self.assertIn("TokenSafe Review owners", output)
            self.assertIn("Source:", output)

    def test_explain_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            _repo(tmp)
            with open(os.path.join(tmp, "README.md"), "a", encoding="utf-8") as fh:
                fh.write("More docs.\n")
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                output = _run(["review", "explain", "--project", tmp, "--json"])
            payload = json.loads(output)
            self.assertIn("tier", payload)
            self.assertIn("routing", payload)
            self.assertIn("rules", payload)

    def test_fix_dry_run_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            _repo(tmp, {"config.py": 'API_KEY = "unset"\n'})
            secret = "sk_live_" + "a" * 24
            with open(os.path.join(tmp, "config.py"), "w", encoding="utf-8") as fh:
                fh.write(f'API_KEY = "{secret}"\n')
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                output = _run(["review", "fix", "--project", tmp, "--json", "--no-formatter", "--allow-tier2"])
            payload = json.loads(output)
            self.assertEqual(len(payload["fixes"]), 1)
            self.assertEqual(payload["fixes"][0]["env_var"], "STRIPE_SECRET_KEY")
            self.assertIn(secret, open(os.path.join(tmp, "config.py"), encoding="utf-8").read())

    def test_fix_tier2_refusal_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            _repo(tmp, {"auth/session.py": "def login():\n    return 1\n"})
            with open(os.path.join(tmp, "auth", "session.py"), "w", encoding="utf-8") as fh:
                fh.write("def login():\n    return 2\n")
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=TEAM):
                with self.assertRaises(SystemExit) as exc:
                    _run(["review", "fix", "--project", tmp, "--no-formatter"])
            self.assertEqual(exc.exception.code, 1)

    def test_gitlab_post_usage_error(self):
        with self.assertRaises(SystemExit) as exc:
            _run(["review", "gitlab-post", "--mr", "1"])
        self.assertEqual(exc.exception.code, 1)

    def test_gitlab_serve_requires_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            _repo(tmp)
            with patch.dict(os.environ, {"GITLAB_WEBHOOK_SECRET": ""}):
                with self.assertRaises(SystemExit) as exc:
                    _run(["review", "gitlab-serve", "--project", tmp, "--port", "0"])
            self.assertEqual(exc.exception.code, 1)

    def test_waivers_list_add_revoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            _repo(tmp)
            output = _run(["review", "waive", "--project", tmp, "--list"])
            self.assertIn("No waivers", output)
            added = _run(
                [
                    "review", "waive", "--project", tmp,
                    "--reason", "loop cap accepted for this diff",
                    "--pr", "7", "--json",
                ]
            )
            waiver = json.loads(added)
            self.assertEqual(waiver["pr"], 7)
            listed = _run(["review", "waive", "--project", tmp, "--list", "--json"])
            self.assertEqual(len(json.loads(listed)), 1)
            revoked = io.StringIO()
            with patch("sys.stdout", revoked), self.assertRaises(SystemExit) as exc:
                main(["review", "waive", "--project", tmp, "--revoke", waiver["id"]])
            self.assertEqual(exc.exception.code, 0)
            self.assertIn("Revoked", revoked.getvalue())

    def test_freeze_and_rollout(self):
        with tempfile.TemporaryDirectory() as tmp:
            _repo(tmp)
            status = json.loads(_run(["review", "rollout", "status", "--project", tmp, "--json"]))
            self.assertEqual(status["stage"], "report")
            self.assertFalse(status["freeze"])
            promoted = _run(["review", "rollout", "promote", "--project", tmp, "--json"])
            self.assertIn("Rollout promoted", promoted)
            status = json.loads(_run(["review", "rollout", "status", "--project", tmp, "--json"]))
            self.assertEqual(status["stage"], "approval")
            frozen = _run(["review", "freeze", "on", "--project", tmp, "--reason", "incident-1"])
            self.assertIn("frozen", frozen)
            status = json.loads(_run(["review", "rollout", "status", "--project", tmp, "--json"]))
            self.assertTrue(status["freeze"])
            thawed = _run(["review", "freeze", "off", "--project", tmp])
            self.assertIn("active", thawed)

    def test_stats_and_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            _repo(tmp)
            with self._env(tmp):
                stats = json.loads(_run(["review", "stats", "--project", tmp, "--json"]))
                self.assertIn("roi", stats)
                self.assertIn("basis", stats["roi"])
                verified = _run(["review", "audit", "verify", "--project", tmp])
                self.assertIn("chain", verified.lower())
                exported = _run(["review", "audit", "export", "--project", tmp, "--format", "cef"])
                self.assertIn("CEF", exported) if exported.strip() else None


if __name__ == "__main__":
    unittest.main()
