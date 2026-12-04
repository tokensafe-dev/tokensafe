"""Repository binding for Review Gatekeeper (GitHub + GitLab).

The panel writes the binding into ``.tokensafe/review.json`` under
``platforms`` — the block ``review_gitlab`` already reads for its base URL and
token variable. These tests pin the URL parsing, the config round-trip (the
normalizer used to drop unknown platform keys) and the validation the panel
relies on.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tokensafe import review_policy  # noqa: E402
from tokensafe.panel import actions  # noqa: E402

ALLOWED = {"allowed": True, "tier": "team", "reason": ""}


class GitRemoteParseTest(unittest.TestCase):
    def test_ssh_scp_form(self):
        parsed = actions._parse_git_remote("git@github.com:tokensafe-dev/tokensafe.git")
        self.assertEqual(parsed["platform"], "github")
        self.assertEqual(parsed["project"], "tokensafe-dev/tokensafe")

    def test_https_form_without_suffix(self):
        parsed = actions._parse_git_remote("https://github.com/tokensafe-dev/tokensafe")
        self.assertEqual(parsed["platform"], "github")
        self.assertEqual(parsed["project"], "tokensafe-dev/tokensafe")

    def test_nested_gitlab_groups_and_ports(self):
        parsed = actions._parse_git_remote("ssh://git@gitlab.example.com:2222/team/sub/app.git")
        self.assertEqual(parsed["platform"], "gitlab")
        self.assertEqual(parsed["host"], "gitlab.example.com")
        self.assertEqual(parsed["project"], "team/sub/app")

    def test_unknown_host_keeps_the_url(self):
        parsed = actions._parse_git_remote("https://bitbucket.org/team/app.git")
        self.assertEqual(parsed["platform"], "")
        self.assertEqual(parsed["project"], "team/app")


class PlatformBindingTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ts-platform-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.ws, True))
        patcher = patch.object(review_policy, "check_access", return_value=ALLOWED)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _stored(self):
        with open(os.path.join(self.ws, ".tokensafe", "review.json"), encoding="utf-8") as handle:
            return json.load(handle)["platforms"]

    def test_github_binding_round_trips(self):
        result = actions.set_platform(
            self.ws, "github", {"repo": "tokensafe-dev/tokensafe", "installation_id": "42"}
        )
        self.assertTrue(result["ok"])
        stored = self._stored()
        self.assertEqual(stored["github"]["repo"], "tokensafe-dev/tokensafe")
        self.assertEqual(stored["github"]["installation_id"], 42)
        facts = actions._platform_facts(self.ws, review_policy.load_config(self.ws))
        self.assertEqual(facts["github"]["repo"], "tokensafe-dev/tokensafe")

    def test_gitlab_binding_round_trips_and_sets_base_url(self):
        actions.set_platform(
            self.ws,
            "gitlab",
            {"base_url": "https://gitlab.example.com/", "project": "team/app", "project_id": "7"},
        )
        stored = self._stored()
        self.assertEqual(stored["gitlab"]["base_url"], "https://gitlab.example.com")
        self.assertEqual(stored["gitlab"]["project"], "team/app")
        self.assertEqual(stored["gitlab"]["project_id"], 7)

    def test_clear_removes_the_binding_only(self):
        actions.set_platform(self.ws, "github", {"repo": "a/b"})
        actions.set_platform(self.ws, "gitlab", {"project": "team/app"})
        result = actions.clear_platform(self.ws, "github")
        self.assertEqual(result["platforms"]["github"]["repo"], "")
        self.assertEqual(self._stored()["gitlab"]["project"], "team/app")

    def test_invalid_input_is_rejected(self):
        for platform, values in (
            ("github", {"repo": "nope"}),
            ("github", {"repo": "a/b", "installation_id": "abc"}),
            ("gitlab", {"base_url": "ftp://gitlab.com", "project": "team/app"}),
            ("gitlab", {"base_url": "https://gitlab.com"}),
            ("gitlab", {"project": "team/app", "project_id": "abc"}),
            ("bitbucket", {"repo": "a/b"}),
        ):
            with self.subTest(platform=platform, values=values):
                with self.assertRaises(ValueError):
                    actions.set_platform(self.ws, platform, values)

    def test_other_platform_keys_survive_normalization(self):
        """_normalize_config used to rebuild `platforms` and silently drop the
        binding; a config with no binding must keep its old hash too."""
        before = review_policy._normalize_config({})["policy_hash"]
        after = review_policy._normalize_config(
            {"platforms": {"github": {"enabled": True}}}
        )["policy_hash"]
        self.assertEqual(before, after)


class PlatformActionDispatchTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ts-platform-dispatch-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.ws, True))
        patcher = patch.object(review_policy, "check_access", return_value=ALLOWED)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_set_and_clear_through_the_action_router(self):
        result = actions.run(
            self.ws, "review_platform_set", {"platform": "github", "repo": "owner/repo"}
        )
        self.assertEqual(result["platforms"]["github"]["repo"], "owner/repo")
        result = actions.run(self.ws, "review_platform_clear", {"platform": "github"})
        self.assertEqual(result["platforms"]["github"]["repo"], "")

    def test_test_action_reports_connection_errors(self):
        actions.set_platform(self.ws, "github", {"repo": "owner/repo"})

        def _raise(*_args, **_kwargs):
            raise OSError("network down")

        with patch.object(actions.urllib.request, "urlopen", side_effect=_raise):
            result = actions.run(self.ws, "review_platform_test", {"platform": "github"})
        self.assertFalse(result["ok"])
        self.assertIn("network down", result["message"])

    def test_test_action_uses_the_configured_token_variable(self):
        actions.set_platform(self.ws, "github", {"repo": "owner/repo", "token_env": "MY_GH_TOKEN"})
        captured = {}

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def _fake(request, timeout=0):
            captured["url"] = request.full_url
            captured["auth"] = request.headers.get("Authorization")
            return _Resp(b'{"full_name": "owner/repo", "private": false, "default_branch": "main"}')

        with patch.dict(os.environ, {"MY_GH_TOKEN": "secret-token"}), \
                patch.object(actions.urllib.request, "urlopen", side_effect=_fake):
            result = actions.run(self.ws, "review_platform_test", {"platform": "github"})

        self.assertTrue(result["ok"], result)
        self.assertEqual(captured["url"], "https://api.github.com/repos/owner/repo")
        self.assertEqual(captured["auth"], "Bearer secret-token")
        self.assertIn("default main", result["message"])

    def test_unknown_action_still_fails(self):
        with self.assertRaises(ValueError):
            actions.run(self.ws, "not_an_action", {})


if __name__ == "__main__":
    unittest.main()
