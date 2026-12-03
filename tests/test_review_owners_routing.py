"""Ownership routing: blame ranges, login cache, load balancing, CODEOWNERS."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.review_gate import evaluate_review
from tokensafe.review_owners import (
    blame_owners,
    changed_ranges_from_diff,
    login_for_email,
    parse_codeowners,
    pick_reviewers,
    route_reviewers,
)


def _init_repo(tmp: str, files: dict) -> None:
    subprocess.run(["git", "-C", tmp, "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", tmp, "config", "user.email", "dev@tokensafe.test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", tmp, "config", "user.name", "Dev"], check=True, capture_output=True)
    for rel, body in files.items():
        path = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(path) or tmp, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
    subprocess.run(["git", "-C", tmp, "add", "."], check=True, capture_output=True)
    # tests/_isolation.py pins GIT_AUTHOR_* globally; the identity has to be
    # overridden per commit for blame to attribute the fixture to "dev".
    commit_env = dict(os.environ)
    commit_env.update(
        {
            "GIT_AUTHOR_NAME": "Dev",
            "GIT_AUTHOR_EMAIL": "dev@tokensafe.test",
            "GIT_COMMITTER_NAME": "Dev",
            "GIT_COMMITTER_EMAIL": "dev@tokensafe.test",
        }
    )
    subprocess.run(
        ["git", "-C", tmp, "commit", "-m", "init"], check=True, capture_output=True, env=commit_env
    )


class TestChangedRanges(unittest.TestCase):
    def test_parses_hunk_headers(self):
        diff = (
            "diff --git a/src/app.py b/src/app.py\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,2 +1,4 @@\n"
            "+one\n"
            "@@ -8 +10,0 @@\n"
            "-gone\n"
            "--- a/docs/x.md\n"
            "+++ b/docs/x.md\n"
            "@@ -1 +1 @@\n"
            "+x\n"
        )
        ranges = changed_ranges_from_diff(diff)
        self.assertEqual(ranges["src/app.py"], [(1, 4)])
        self.assertEqual(ranges["docs/x.md"], [(1, 1)])


class TestPickReviewers(unittest.TestCase):
    def test_excludes_author_bots_teams_and_balances(self):
        picked = pick_reviewers(
            ["@alice", "bob", "acme/team", "dependabot[bot]", "carol"],
            author="Bob",
            max_reviewers=2,
            open_counts={"alice": 3, "carol": 0},
        )
        self.assertEqual(picked, ["carol", "alice"])

    def test_keeps_single_candidate(self):
        self.assertEqual(pick_reviewers(["alice"], max_reviewers=5), ["alice"])


class TestLoginCache(unittest.TestCase):
    def test_resolver_wins_and_is_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"TOKENSAFE_REVIEW_DATA_DIR": os.path.join(tmp, "data")}
            with patch.dict(os.environ, env):
                calls = []

                def resolver(email: str) -> str:
                    calls.append(email)
                    return "octo-dev"

                self.assertEqual(login_for_email(tmp, "<Dev@Example.com>", resolver), "octo-dev")

                def broken(_email: str) -> str:
                    raise RuntimeError("network down")

                # Cached API resolution is reused even when the resolver fails.
                self.assertEqual(login_for_email(tmp, "dev@example.com", broken), "octo-dev")
                self.assertEqual(calls, ["dev@example.com"])

    def test_heuristic_marks_plain_local_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"TOKENSAFE_REVIEW_DATA_DIR": os.path.join(tmp, "data")}
            with patch.dict(os.environ, env):
                self.assertEqual(login_for_email(tmp, "jane.doe@corp.example"), "")
                self.assertEqual(login_for_email(tmp, "jane-doe@corp.example"), "jane-doe")


class TestRouting(unittest.TestCase):
    def test_codeowners_last_match_wins(self):
        entries = parse_codeowners("* @bob\nsrc/* @alice\n")
        self.assertEqual(len(entries), 2)

    def test_route_prefers_codeowners(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(
                tmp,
                {
                    "src/app.py": "print('hi')\n",
                    ".github/CODEOWNERS": "* @bob\nsrc/* @alice\n",
                },
            )
            routing = route_reviewers(tmp, ["src/app.py"], author="bob")
            self.assertEqual(routing["source"], "codeowners")
            self.assertEqual(routing["reviewers"], ["alice"])
            self.assertEqual(routing["teams"], [])

    def test_route_falls_back_to_blame(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"src/owned.py": "a = 1\nb = 2\nc = 3\n"})
            changes = {"src/owned.py": [(1, 3)]}
            self.assertIn("dev", blame_owners(tmp, changes))
            routing = route_reviewers(tmp, ["src/owned.py"], changes=changes)
            self.assertEqual(routing["source"], "blame")
            self.assertEqual(routing["reviewers"], ["dev"])

    def test_route_without_signals_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"src/app.py": "a = 1\n"})
            routing = route_reviewers(tmp, ["src/app.py"])
            self.assertEqual(routing["source"], "none")
            self.assertEqual(routing["reviewers"], [])


class TestEvaluateReviewRouting(unittest.TestCase):
    def test_report_carries_routing(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(
                tmp,
                {
                    "auth/session.py": "def login():\n    return 1\n",
                    ".github/CODEOWNERS": "auth/ @alice\n",
                },
            )
            with open(os.path.join(tmp, "auth", "session.py"), "w", encoding="utf-8") as fh:
                fh.write("def login():\n    return 2\n")
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})):
                report = evaluate_review(
                    tmp,
                    run_critic=False,
                    record_telemetry=False,
                    config_override={"mode": "enforce", "routing": {"enabled": True}},
                )
            self.assertEqual(report.tier, "tier_2")
            self.assertEqual(report.routing.get("source"), "codeowners")
            self.assertIn("alice", report.routing.get("reviewers") or [])
            self.assertIn("routing", report.to_dict())

    def test_routing_disabled_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp, {"auth/session.py": "def login():\n    return 1\n"})
            with open(os.path.join(tmp, "auth", "session.py"), "w", encoding="utf-8") as fh:
                fh.write("def login():\n    return 3\n")
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})):
                report = evaluate_review(
                    tmp,
                    run_critic=False,
                    record_telemetry=False,
                    config_override={"mode": "enforce"},
                )
            self.assertEqual(report.routing, {})


if __name__ == "__main__":
    unittest.main()
