"""Project memory: decisions, known-good commands, notes — machine-local.

Pins the contract: memory survives sessions, never lands in the workspace,
redacts secrets, dedupes, caps growth, and ranks a real test command above
noise.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.project_memory import (
    MAX_COMMANDS,
    MAX_DECISIONS,
    ProjectMemory,
    is_noise_text,
    memory_path,
)


class ProjectMemoryTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_memory_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_memory_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.memory = ProjectMemory(self.ws)

    def test_memory_lives_outside_the_workspace(self):
        self.memory.remember("decision", "Use atomic writes for OUMV mutations")
        path = memory_path(self.ws)
        self.assertTrue(os.path.exists(path))
        self.assertFalse(path.startswith(os.path.realpath(self.ws)))
        self.assertEqual(os.listdir(self.ws), [])

    def test_a_second_instance_reads_the_same_memory(self):
        self.memory.remember("decision", "The Go API is the contract", files=["pkg/config/config.go"])
        reread = ProjectMemory(self.ws).recall("contract")
        self.assertEqual(len(reread["decisions"]), 1)
        self.assertEqual(reread["decisions"][0]["files"], ["pkg/config/config.go"])

    def test_duplicate_decisions_are_deduped_and_capped(self):
        first = self.memory.remember("decision", "Keep fixtures additive")
        second = self.memory.remember("decision", "Keep   fixtures additive")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.memory.load()["decisions"]), 1)

        for i in range(MAX_DECISIONS + 10):
            self.memory.remember("note", f"note {i}")
        self.assertLessEqual(len(self.memory.load()["notes"]), MAX_DECISIONS)

    def test_known_good_commands_are_ranked_and_noise_is_ignored(self):
        self.assertIsNone(self.memory.record_command("ls -la"))
        self.assertIsNone(self.memory.record_command("cd src"))

        self.memory.record_command("python3 -m unittest discover tests", exit_code=0)
        self.memory.record_command("npm test", exit_code=1)
        self.memory.record_command("python3 -m unittest discover tests", exit_code=0)

        self.assertEqual(
            self.memory.preferred_command("test"),
            "python3 -m unittest discover tests",
        )
        entries = self.memory.load()["commands"]
        failing = next(item for item in entries if item["cmd"] == "npm test")
        self.assertEqual(failing["fail"], 1)
        passing = next(item for item in entries if item["cmd"].startswith("python3"))
        self.assertEqual(passing["ok"], 2)

    def test_a_process_listing_is_not_filed_as_a_test_command(self):
        from tokensafe.project_memory import _command_kind
        self.assertEqual(_command_kind('ps aux | grep "unittest discover" | head -n 5'), "other")
        self.assertIsNone(self.memory.record_command('ps aux | grep "unittest discover" | head -n 5'))
        self.assertEqual(_command_kind("cd tokensafe-site && bun run test"), "test")
        self.assertEqual(_command_kind("git commit -m 'fix the build'"), "git")
        self.assertEqual(_command_kind("npx vitest run"), "test")

    def test_commands_are_capped(self):
        for i in range(MAX_COMMANDS + 15):
            self.memory.record_command(f"pytest tests/test_{i}.py", exit_code=0)
        self.assertLessEqual(len(self.memory.load()["commands"]), MAX_COMMANDS)

    def test_secrets_are_redacted_before_the_write(self):
        secret = "AKIA" + "0" * 16
        self.memory.remember("note", f"deploy key {secret} rotates monthly")
        with open(memory_path(self.ws), "r", encoding="utf-8") as handle:
            raw = handle.read()
        self.assertNotIn(secret, raw)
        stored = json.loads(raw)
        self.assertIn("rotates monthly", stored["notes"][0]["text"])

    def test_forget_removes_by_id(self):
        entry = self.memory.remember("decision", "Temporary decision")
        self.assertTrue(self.memory.forget(entry["id"]))
        self.assertEqual(self.memory.load()["decisions"], [])
        self.assertFalse(self.memory.forget("missing-id"))

    def test_summary_is_bounded_and_mentions_the_test_command(self):
        self.memory.record_command("pytest -q", exit_code=0)
        self.memory.remember("decision", "Prefer the single index over four caches")
        summary = self.memory.summary(max_chars=120)
        self.assertLessEqual(len(summary), 120)
        self.assertIn("pytest", summary)
        self.assertIn("decision", summary)

    def test_a_corrupt_file_degrades_to_empty_memory(self):
        path = memory_path(self.ws)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual(self.memory.load()["decisions"], [])
        self.memory.remember("note", "still writable")
        self.assertEqual(len(self.memory.load()["notes"]), 1)

    def test_the_routing_brief_carries_the_memory_line(self):
        with open(os.path.join(self.ws, "package.json"), "w", encoding="utf-8") as handle:
            handle.write('{"dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}')
        self.memory.record_command("pytest -q", exit_code=0)
        self.memory.remember("decision", "Keep one index for graph and text")

        from tokensafe.session_brief import build_workspace_brief

        brief = build_workspace_brief(self.ws)
        self.assertIn("Project memory", brief)
        self.assertIn("pytest -q", brief)

    def test_noise_fragments_are_rejected(self):
        garbage = [
            "...Cuts the read The agent gets only the function it is changing instead of the whole file",
            "- CTA [expanded] [ref=e16] [cursor=pointer]",
            "Created At: 2026-12-07T21:23:01+02:00 Completed At: 2026-12-07T21:23:03+02:00",
            "Add why to session_context(action='remember', kind='decision') and catch constraints",
        ]
        for text in garbage:
            self.assertTrue(is_noise_text(text), text)
        self.assertFalse(is_noise_text("We do not use BM25 for Russian prompts because synonyms miss."))

    def test_legacy_noise_is_hidden_but_prune_counts_it(self):
        self.memory.remember("decision", "Keep fixtures additive and isolated per test")
        path = memory_path(self.ws)
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        data["decisions"].insert(0, {
            "id": "legacy000001",
            "kind": "decision",
            "source": "auto_stop",
            "text": "- CTA [expanded] [ref=e16] [cursor=pointer]",
            "files": [],
            "ts": 1.0,
        })
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        self.assertEqual(len(self.memory.visible_entries("decisions")), 1)
        self.assertNotIn("[ref=", self.memory.summary(max_chars=300))
        report = self.memory.prune_noise(dry_run=True)
        self.assertEqual(report["removed"], 1)
        self.assertEqual(len(self.memory.load()["decisions"]), 2)
        self.memory.prune_noise(dry_run=False)
        self.assertEqual(len(self.memory.load()["decisions"]), 1)

    def test_pending_candidates_need_confirmation(self):
        self.assertIsNone(self.memory.add_pending("The CTA [expanded] [ref=e1] is a snapshot"))
        entry = self.memory.add_pending("Serialize refresh rotation with a per-user lock")
        self.assertIsNotNone(entry)
        self.assertEqual([e["id"] for e in self.memory.pending()], [entry["id"]])
        self.assertEqual(self.memory.visible_entries("decisions"), [])
        confirmed = self.memory.confirm(entry["id"])
        self.assertEqual(confirmed["source"], "manual")
        self.assertEqual(self.memory.pending(), [])
        self.assertEqual(len(self.memory.visible_entries("decisions")), 1)
        second = self.memory.add_pending("Keep the Go API as the contract for every client")
        self.assertTrue(self.memory.drop(second["id"]))
        self.assertEqual(self.memory.pending(), [])

    def test_user_constraints_outrank_agent_decisions(self):
        self.memory.remember("decision", "Use optimistic retries for refresh rotation", source="auto_stop", author="agent")
        self.memory.remember("decision", "Never use retries for refresh rotation, the race repeats", source="auto_stop", author="user")
        top = self.memory.recall("rotation")["decisions"][0]
        self.assertEqual(top["author"], "user")

    def test_files_are_stored_relative_to_the_workspace(self):
        target = os.path.join(self.ws, "pkg", "auth.py")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        open(target, "w", encoding="utf-8").close()
        outside_dir = tempfile.mkdtemp(prefix="tokensafe_memory_outside_")
        self.addCleanup(shutil.rmtree, outside_dir, ignore_errors=True)
        outside = os.path.join(outside_dir, "hosts")
        open(outside, "w", encoding="utf-8").close()
        self.memory.remember("decision", "Rotate refresh tokens in one place", files=[target, outside])
        files = self.memory.load()["decisions"][0]["files"]
        self.assertEqual(files, ["pkg/auth.py", "hosts"])

    def test_summary_renders_notes_and_preferences(self):
        self.memory.remember("note", "Landing page hero copy is frozen until Friday")
        self.assertIn("note(s)", self.memory.summary(max_chars=300))
        self.memory.remember("preference", "test_runner = tokensafe tests")
        summary = ProjectMemory(self.ws).summary(max_chars=300)
        self.assertIn("prefs:", summary)

    def test_stats_counts_constraints_acceptance_and_repeats(self):
        self.memory.remember("decision", "Never use BM25 for Russian prompts", source="auto_stop", author="user")
        self.memory.remember("decision", "Never use BM25 for Russian prompts", source="auto_stop", author="user")
        self.memory.remember("decision", "Use optimistic retries for rotation", source="auto_stop", author="agent")
        candidate = self.memory.add_pending("Serialize rotation with a per-user lock")
        self.memory.confirm(candidate["id"])
        dropped = self.memory.add_pending("Keep the API contract stable for clients")
        self.memory.drop(dropped["id"])
        stats = self.memory.stats(days=30)
        self.assertEqual(stats["constraints"], 1)
        self.assertEqual(stats["agent_decisions"], 2)
        self.assertEqual(stats["confirmed"], 1)
        self.assertEqual(stats["dropped"], 1)
        self.assertEqual(stats["acceptance_pct"], 50)
        self.assertEqual(stats["repeats"], 1)

    def test_prune_all_projects_covers_every_root(self):
        from tokensafe.project_memory import prune_all_projects

        other = tempfile.mkdtemp(prefix="tokensafe_memory_ws2_")
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        self.memory.remember("decision", "Keep fixtures additive and isolated per test")
        ProjectMemory(other).remember("decision", "First window timeout is twenty seconds flat")
        for root in (self.ws, other):
            path = memory_path(root)
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            data["decisions"].insert(0, {
                "id": "legacy",
                "kind": "decision",
                "source": "auto_stop",
                "text": "- CTA [expanded] [ref=e1]",
                "files": [],
                "ts": 1.0,
            })
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(data, handle)
        report = prune_all_projects(dry_run=False)
        self.assertEqual(report["removed"], 2)
        self.assertEqual(report["projects"], 2)
        self.assertEqual(len(ProjectMemory(other).visible_entries("decisions")), 1)

    def test_brief_shows_one_pending_candidate(self):
        with open(os.path.join(self.ws, "package.json"), "w", encoding="utf-8") as handle:
            handle.write('{"dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}')
        candidate = self.memory.add_pending("Serialize refresh rotation with a per-user lock")
        from tokensafe.session_brief import build_workspace_brief

        brief = build_workspace_brief(self.ws)
        self.assertIn("memory pending", brief)
        self.assertIn(f"tokensafe memory confirm {candidate['id']}", brief)


if __name__ == "__main__":
    unittest.main()
