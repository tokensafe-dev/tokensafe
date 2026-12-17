"""Tests for GitHub reviewer requests with users and @org/team mentions."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from tokensafe import review_github_app as app


class TestTeamReviewers(unittest.TestCase):
    def test_split_targets(self):
        users, teams = app._split_reviewer_targets(["@acme/core", "alice", "bob", "@acme/core", "@other/platform"])
        self.assertEqual(users, ["alice", "bob"])
        self.assertEqual(teams, ["core", "platform"])

    def test_request_body_separates_teams(self):
        captured = {}

        def fake_request(method, url, token, body=None):
            captured["body"] = body
            return 201, {}

        with patch.object(app, "_gh_request", side_effect=fake_request):
            result = app._request_reviewers("acme", "web", 7, "tok", ["alice", "@acme/core"])
        self.assertEqual(captured["body"], {"reviewers": ["alice"], "team_reviewers": ["core"]})
        self.assertEqual(result["requested"], ["alice"])
        self.assertEqual(result["requested_teams"], ["core"])

    def test_request_body_team_only(self):
        captured = {}

        def fake_request(method, url, token, body=None):
            captured["body"] = body
            return 201, {}

        with patch.object(app, "_gh_request", side_effect=fake_request):
            result = app._request_reviewers("acme", "web", 7, "tok", ["@acme/core"])
        self.assertEqual(captured["body"], {"team_reviewers": ["core"]})
        self.assertEqual(result["requested"], [])

    def test_empty_targets_skipped(self):
        result = app._request_reviewers("acme", "web", 7, "tok", ["", "@"])
        self.assertTrue(result["skipped"])


if __name__ == "__main__":
    unittest.main()
