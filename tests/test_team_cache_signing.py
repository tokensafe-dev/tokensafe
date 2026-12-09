import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from tokensafe import team_cache, team_signing
from tokensafe.team_cache import TeamCache
from tokensafe.team_signing import TeamSigning, canonical_message, verify_entry


class SigningIdentityTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ts_home_")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.env = mock.patch.dict(os.environ, {"TOKENSAFE_HOME": self.home, "TOKENSAFE_TEAM_CACHE": "1"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        team_signing._registered.clear()
        team_signing._rotation_blocked.clear()

    def test_identity_is_created_private_and_outside_any_repo(self):
        identity = team_signing.load_or_create_identity()
        self.assertIsNotNone(identity)
        path = team_signing.identity_path()
        self.assertTrue(path.startswith(self.home))
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o600, "the private key must be 0600")
        self.assertEqual(os.path.basename(os.path.dirname(path)), os.path.basename(self.home))

        again = team_signing.load_or_create_identity()
        self.assertEqual(identity["key_id"], again["key_id"], "identity must be stable")
        self.assertEqual(identity["private_key"], again["private_key"])

    def test_public_key_matches_key_id(self):
        identity = team_signing.load_or_create_identity()
        import base64
        import hashlib
        pub = base64.b64decode(identity["public_key"])
        expected = base64.urlsafe_b64encode(hashlib.sha256(pub).digest()[:12]).decode().rstrip("=")
        self.assertEqual(identity["key_id"], expected)

    def test_canonical_message_golden_vector(self):
        # Must match services.CacheSignatureMessage in tokensafe-api.
        msg = canonical_message("abcd1234efgh", "team_mistake", "HASH-1", "value", 7, 1700000000)
        import hashlib
        digest = hashlib.sha256(b"value").hexdigest()
        expected = "tscache1\nabcd1234efgh\nTEAM_MISTAKE\nhash-1\n%s\n7\n1700000000" % digest
        self.assertEqual(msg.decode("utf-8"), expected)

    def test_sign_entry_registers_once_and_verifies(self):
        calls = []

        def fake_register(cloud_url, lic_key, identity):
            calls.append((cloud_url, identity["key_id"]))
            return True

        with mock.patch.object(team_signing, "_register", new=fake_register):
            fields = TeamSigning.sign_entry(
                "https://cloud.test", "TS2.lic", "TEAM_MISTAKE", "hash-1", "run gofmt", 12)
            self.assertTrue(fields.get("key_id"))
            identity = team_signing.load_or_create_identity()
            self.assertEqual(fields["key_id"], identity["key_id"])
            self.assertTrue(verify_entry(
                identity["public_key"], fields["key_id"], "TEAM_MISTAKE", "hash-1",
                "run gofmt", 12, fields["issued_at"], fields["signature"]))
            self.assertFalse(verify_entry(
                identity["public_key"], fields["key_id"], "TEAM_MISTAKE", "hash-1",
                "tampered", 12, fields["issued_at"], fields["signature"]))
            self.assertEqual(len(calls), 1)

    def test_sign_entry_without_registration_is_unsigned(self):
        with mock.patch.object(team_signing, "_register", new=lambda *a, **k: False):
            self.assertEqual(
                TeamSigning.sign_entry("https://cloud.test", "TS2.lic", "PROMPT", "h", "v", 1),
                {},
            )

    def test_signing_can_be_disabled(self):
        with mock.patch.dict(os.environ, {"TOKENSAFE_TEAM_SIGNING": "0"}):
            self.assertEqual(
                TeamSigning.sign_entry("https://cloud.test", "TS2.lic", "PROMPT", "h", "v", 1),
                {},
            )


class PutSignsPayloadTest(unittest.TestCase):
    def setUp(self):
        from tokensafe import team_outbox

        self.home = tempfile.mkdtemp(prefix="ts_home_put_")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.env = mock.patch.dict(os.environ, {"TOKENSAFE_HOME": self.home, "TOKENSAFE_TEAM_CACHE": "1"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        team_signing._registered.clear()
        team_signing._rotation_blocked.clear()
        # The flush is driven synchronously below instead of by the shared
        # background thread, so the assertion is deterministic.
        team_outbox.disable_background()
        self.addCleanup(team_outbox.enable_background)

    def test_put_includes_a_verifiable_signature(self):
        from tokensafe import team_outbox

        captured = []

        class FakeResponse:
            status = 200

            def read(self, _limit=-1):
                return b'{"results":[{"index":0,"success":true}]}'

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None, context=None):
            captured.append(req)
            done.set()
            return FakeResponse()

        with mock.patch.object(TeamCache, "_get_cloud_url", new=classmethod(lambda cls: "https://cloud.test")), \
                mock.patch.object(TeamCache, "_is_in_cooldown", new=classmethod(lambda cls, *a, **k: False)), \
                mock.patch.object(TeamCache, "_is_team_tier", new=classmethod(lambda cls: (True, "TS2.lic"))), \
                mock.patch("tokensafe.team_policy.TeamPolicy.is_sync_allowed", return_value=True), \
                mock.patch.object(team_signing, "_register", new=lambda *a, **k: True), \
                mock.patch("urllib.request.urlopen", new=fake_urlopen):
            TeamCache.put("TEAM_MISTAKE", "hash-put", "prefer pnpm over npm", tokens_saved=9)
            team_outbox.flush()

        body = json.loads(captured[0].data.decode("utf-8"))
        self.assertIn("entries", body, "puts are flushed through the batch endpoint")
        payload = body["entries"][0]
        self.assertEqual(payload["type"], "TEAM_MISTAKE")
        self.assertEqual(payload["tokens_saved"], 9)
        self.assertIn("key_id", payload)
        self.assertIn("signature", payload)
        self.assertIn("issued_at", payload)
        identity = team_signing.load_or_create_identity()
        self.assertTrue(verify_entry(
            identity["public_key"], payload["key_id"], payload["type"], payload["hash"],
            payload["value"], payload["tokens_saved"], payload["issued_at"], payload["signature"]))


class RepoNamespaceTest(unittest.TestCase):
    def setUp(self):
        TeamCache._repo_scope_cache.clear()

    def _make_repo(self, remote: str) -> str:
        root = tempfile.mkdtemp(prefix="repo_ns_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        subprocess.run(["git", "init", "-b", "main", root], check=True,
                       capture_output=True, text=True)
        if remote:
            subprocess.run(["git", "-C", root, "remote", "add", "origin", remote],
                           check=True, capture_output=True, text=True)
        return root

    def _scope(self, root: str) -> str:
        with mock.patch.object(team_cache.os, "getcwd", return_value=root):
            TeamCache._repo_scope_cache.clear()
            return TeamCache._repo_scope()

    def test_same_remote_shares_one_namespace_across_clones(self):
        a = self._make_repo("git@github.com:acme/service.git")
        b = self._make_repo("https://github.com/acme/service")
        self.assertEqual(self._scope(a), self._scope(b),
                         "clones of one repository must share a cache namespace")

    def test_different_remotes_and_local_repos_are_separate(self):
        a = self._make_repo("git@github.com:acme/service.git")
        b = self._make_repo("git@github.com:acme/other.git")
        c = self._make_repo("")
        self.assertNotEqual(self._scope(a), self._scope(b))
        self.assertNotEqual(self._scope(a), self._scope(c))
        self.assertNotEqual(self._scope(b), self._scope(c))

    def test_scoped_key_embeds_the_repo_namespace(self):
        root = self._make_repo("git@github.com:acme/service.git")
        with mock.patch.object(team_cache.os, "getcwd", return_value=root):
            TeamCache._repo_scope_cache.clear()
            key = TeamCache.scoped_key("SKELETON", "src/svc.py::alpha")
        self.assertTrue(key.startswith("repo:"))
        self.assertTrue(key.endswith("|src/svc.py::alpha"))
        plain = TeamCache.scoped_key("PROMPT", "prompt text")
        self.assertEqual(plain, "prompt text", "PROMPT is not repo scoped")


if __name__ == "__main__":
    unittest.main()
