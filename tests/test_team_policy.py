import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from tokensafe import team_policy
from tokensafe.mistakes import MistakesLedger
from tokensafe.team_cache import TeamCache
from tokensafe.team_policy import TeamPolicy


class _PolicyCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_team_policy_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = os.path.join(self.root, "home")
        os.makedirs(self.home, exist_ok=True)
        self.repo = os.path.join(self.root, "repo")
        os.makedirs(os.path.join(self.repo, ".tokensafe"), exist_ok=True)
        self.env = mock.patch.dict(
            os.environ,
            {"TOKENSAFE_HOME": self.home, "TOKENSAFE_DATA_DIR": os.path.join(self.root, "data"), "TOKENSAFE_TEAM_CACHE": "1"},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        team_policy._cache.update({"path": "", "stamp": None, "policy": None})

    def _write_policy(self, data, base=None):
        base = base or self.repo
        path = os.path.join(base, ".tokensafe" if base == self.repo else "", "team.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        return path

    def test_defaults_deny_sync(self):
        # Audit P0-4: strict opt-in — nothing leaves the machine without a
        # team.json that explicitly allows it.
        self.assertFalse(TeamPolicy.is_sync_allowed("SKELETON", self.repo))
        self.assertFalse(TeamPolicy.is_sync_allowed("TEAM_MISTAKE", self.repo))
        ok, _ = TeamPolicy.mistake_trust({"summary": "x"}, self.repo)
        self.assertTrue(ok)

    def test_sync_types_allowlist(self):
        self._write_policy({"sync_types": ["PROMPT", "prompt_tmpl"]})
        self.assertTrue(TeamPolicy.is_sync_allowed("PROMPT", self.repo))
        self.assertTrue(TeamPolicy.is_sync_allowed("PROMPT_TMPL", self.repo))
        self.assertFalse(TeamPolicy.is_sync_allowed("SKELETON", self.repo))

    def test_disable_sync_blocks_all_types(self):
        self._write_policy({"disable_sync": True})
        self.assertFalse(TeamPolicy.is_sync_allowed("PROMPT", self.repo))

    def test_require_signed_mistakes(self):
        self._write_policy({"require_signed_mistakes": True})
        rejected, reason = TeamPolicy.mistake_trust({"summary": "x"}, self.repo)
        self.assertFalse(rejected)
        self.assertIn("unsigned", reason)
        ok, _ = TeamPolicy.mistake_trust(
            {"summary": "x", "key_id": "abc123def456", "signature": "c2ln"}, self.repo)
        self.assertTrue(ok)

    def test_pinned_keys_limit_the_signers(self):
        self._write_policy({"pinned_mistake_keys": ["abc123def456"]})
        ok, _ = TeamPolicy.mistake_trust(
            {"summary": "x", "key_id": "abc123def456", "signature": "c2ln"}, self.repo)
        self.assertTrue(ok)
        ok, reason = TeamPolicy.mistake_trust(
            {"summary": "x", "key_id": "someoneelse", "signature": "c2ln"}, self.repo)
        self.assertFalse(ok)
        self.assertIn("not pinned", reason)
        ok, _ = TeamPolicy.mistake_trust({"summary": "x"}, self.repo)
        self.assertFalse(ok, "an unsigned entry cannot match a pinned set")

    def test_user_level_policy_applies_when_the_repo_has_none(self):
        os.makedirs(os.path.join(self.home, ".tokensafe"), exist_ok=False)
        with open(os.path.join(self.home, "team.json"), "w", encoding="utf-8") as handle:
            json.dump({"sync_types": ["PROMPT"]}, handle)
        empty_repo = os.path.join(self.root, "empty")
        os.makedirs(empty_repo, exist_ok=True)
        self.assertTrue(TeamPolicy.is_sync_allowed("PROMPT", empty_repo))
        self.assertFalse(TeamPolicy.is_sync_allowed("SKELETON", empty_repo))

    def test_repo_policy_overrides_the_user_level_default(self):
        with open(os.path.join(self.home, "team.json"), "w", encoding="utf-8") as handle:
            json.dump({"disable_sync": True}, handle)
        self._write_policy({"sync_types": ["SKELETON"]})
        self.assertTrue(TeamPolicy.is_sync_allowed("SKELETON", self.repo))
        self.assertFalse(TeamPolicy.is_sync_allowed("PROMPT", self.repo))

    def test_invalid_json_falls_back_to_defaults(self):
        path = os.path.join(self.repo, ".tokensafe", "team.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertFalse(TeamPolicy.is_sync_allowed("SKELETON", self.repo))

    def test_put_honours_the_sync_allowlist(self):
        self._write_policy({"sync_types": ["PROMPT"]})
        queued = []
        with mock.patch.object(TeamCache, "_is_team_tier", return_value=(True, "TS2.lic")), \
                mock.patch.object(TeamCache, "_get_cloud_url", return_value="https://cloud.test"), \
                mock.patch.object(TeamCache, "_is_in_cooldown", return_value=False), \
                mock.patch.object(team_policy, "policy_path", return_value=os.path.join(
                    self.repo, ".tokensafe", "team.json")), \
                mock.patch("tokensafe.team_outbox.enqueue",
                           side_effect=lambda payload: queued.append(payload) or True), \
                mock.patch.object(os, "getcwd", return_value=self.repo):
            TeamCache.put("SKELETON", "k", "value")
            self.assertEqual(queued, [], "SKELETON is not in sync_types")
            TeamCache.put("PROMPT", "k", "value")
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["type"], "PROMPT")

    def test_team_mistake_filter_applies_the_trust_policy(self):
        self._write_policy({"require_signed_mistakes": True})
        now = time.time()
        repo_fp = TeamCache._repo_scope_cache.get(self.repo)
        with mock.patch.object(os, "getcwd", return_value=self.repo):
            repo_fp = TeamCache._repo_scope()
        entries = [
            {"repo": repo_fp, "timestamp": now, "summary": "unsigned"},
            {"repo": repo_fp, "timestamp": now, "summary": "signed",
             "key_id": "abc123def456", "signature": "c2ln"},
        ]
        with mock.patch.object(team_policy, "policy_path", return_value=os.path.join(
                self.repo, ".tokensafe", "team.json")):
            filtered = MistakesLedger._filter_team_mistakes(entries, self.repo, now)
        self.assertEqual([e["summary"] for e in filtered], ["signed"])


if __name__ == "__main__":
    unittest.main()
