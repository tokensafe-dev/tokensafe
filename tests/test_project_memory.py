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


if __name__ == "__main__":
    unittest.main()
