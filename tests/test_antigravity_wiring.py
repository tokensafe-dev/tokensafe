"""Antigravity manifest and transcript-discovery regressions."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class AntigravityManifestTest(unittest.TestCase):
    def test_pretool_matcher_covers_session_context_and_mcp_tools(self):
        with open(os.path.join(PROJECT_ROOT, "hooks.json"), encoding="utf-8") as handle:
            manifest = json.load(handle)["token-optimizer"]
        matcher = manifest["PreToolUse"][0]["matcher"]
        for tool in (
            "session_context", "scoped_search", "smart_read_file", "apply_edits",
            "repo_map", "run_helper", "oumv", "review_gatekeeper",
        ):
            self.assertIn(tool, matcher)

    def test_user_prompt_submit_uses_the_prompt_hook(self):
        with open(os.path.join(PROJECT_ROOT, "hooks.json"), encoding="utf-8") as handle:
            manifest = json.load(handle)["token-optimizer"]
        command = manifest["UserPromptSubmit"][0]["command"]
        self.assertIn("user_prompt_submit.py", command)


class TranscriptFullDiscoveryTest(unittest.TestCase):
    def test_transcript_full_is_discovered(self):
        from tokensafe.transcript_analyzer import discover_transcript_paths
        tmp = tempfile.mkdtemp(prefix="ts_transcript_full_")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        path = os.path.join(
            tmp, ".gemini", "antigravity", "brain", "conv-1",
            ".system_generated", "logs", "transcript_full.jsonl",
        )
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        with patch.dict(os.environ, {"HOME": tmp}):
            found = discover_transcript_paths("antigravity")
        self.assertIn(path, [item[1] for item in found])


if __name__ == "__main__":
    unittest.main()
