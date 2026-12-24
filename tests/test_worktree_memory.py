"""Tests for linked git worktree shared project_key and legacy migration."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from tokensafe import context_bus
from tokensafe.paths import resolve_git_common_dir
from tokensafe.project_memory import ProjectMemory, _legacy_memory_path, _legacy_project_key, project_key
from tokensafe.session_handoff import handoffs_path
from tokensafe.superseded import SupersededPruner


def _git(cwd, *args):
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class WorktreeMemoryTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="ts_wt_test_")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="ts_wt_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        env.start()
        self.addCleanup(env.stop)

        self.repo = os.path.join(self.base, "repo")
        self.wt = os.path.join(self.base, "repo-wt")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test")
        with open(os.path.join(self.repo, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("print('hello')\n")
        _git(self.repo, "add", "app.py")
        _git(self.repo, "commit", "-m", "init")
        _git(self.repo, "worktree", "add", "-b", "feat-a", self.wt)

    def test_shared_common_dir_and_keys_across_worktrees(self):
        common_main = resolve_git_common_dir(self.repo)
        common_wt = resolve_git_common_dir(self.wt)
        self.assertIsNotNone(common_main)
        self.assertEqual(common_main, common_wt)
        self.assertEqual(project_key(self.repo), project_key(self.wt))
        self.assertEqual(context_bus.bus_path(self.repo), context_bus.bus_path(self.wt))
        self.assertEqual(handoffs_path(self.repo), handoffs_path(self.wt))

    def test_memory_and_context_bus_shared_between_worktrees(self):
        mem_main = ProjectMemory(self.repo)
        mem_main.remember("decision", "Use staging port 7443 for integration tests", author="user", topic="staging-port")
        context_bus.publish(self.repo, "Auth middleware updated in main worktree", kind="change", session_id="s1")

        mem_wt = ProjectMemory(self.wt)
        recalled = mem_wt.recall("staging port 7443", limit=5)
        self.assertFalse(recalled["zero_inject"])
        self.assertTrue(any("7443" in e["text"] for e in recalled["decisions"]))

        shared = context_bus.recent(self.wt, exclude_session="s2")
        self.assertTrue(any("Auth middleware updated" in e["text"] for e in shared))

    def test_non_destructive_legacy_migration(self):
        legacy_path = _legacy_memory_path(self.wt)
        os.makedirs(os.path.dirname(legacy_path), exist_ok=True)
        legacy_payload = {
            "version": 2,
            "updated_at": 1700000000.0,
            "decisions": [
                {
                    "id": "old123",
                    "kind": "decision",
                    "source": "manual",
                    "author": "user",
                    "text": "Legacy decision kept across worktree migration",
                    "files": ["app.py"],
                    "ts": 1700000000.0,
                }
            ],
            "notes": [],
            "pending": [],
            "preferences": {},
            "commands": [],
            "stats": {},
        }
        with open(legacy_path, "w", encoding="utf-8") as fh:
            json.dump(legacy_payload, fh)

        mem_wt = ProjectMemory(self.wt)
        loaded = mem_wt.load()
        self.assertEqual(loaded.get("migrated_from"), _legacy_project_key(self.wt))
        self.assertTrue(os.path.isfile(mem_wt.path))
        self.assertTrue(os.path.isfile(legacy_path))  # non-destructive
        self.assertTrue(any(e["id"] == "old123" and e["trust_ring"] == "U" for e in loaded["decisions"]))

    def test_superseded_pruner_stays_isolated_per_worktree(self):
        main_file = os.path.join(self.repo, "app.py")
        wt_file = os.path.join(self.wt, "app.py")
        steps = [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": wt_file}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "print('hello') " * 40}],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t2", "name": "edit_file", "input": {"path": main_file}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "edited"}],
            },
        ]
        pruned, count, _saved, _stats = SupersededPruner.prune_steps(steps)
        self.assertEqual(count, 0)
        self.assertEqual(pruned, steps)


if __name__ == "__main__":
    unittest.main()
