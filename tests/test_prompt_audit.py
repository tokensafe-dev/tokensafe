"""Prompt audit: anti-patterns in always-on instructions, priced in calls."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe import prompt_audit


class PatternTest(unittest.TestCase):
    def _patterns(self, text):
        findings = prompt_audit.audit_text(text, path="t.md", known_tools=set(),
                                           known_commands=set())
        return {item["pattern"] for item in findings}

    def test_each_pattern_fires_on_its_text(self):
        samples = {
            "verify_ritual": "After any refund, double-check the order.",
            "intermediate_review": "Review each step before you continue.",
            "reasoning_scaffold": "Please think step by step about the task.",
            "fixed_process": "Always start by reading the config file.",
            "amplifier": "IMPORTANT: use the search tool for lookups.",
            "resource_misstatement": "Keep the prompt below 200k tokens.",
        }
        for pattern, text in samples.items():
            self.assertIn(pattern, self._patterns(text), text)

    def test_a_neutral_rule_is_clean(self):
        text = (
            "Use the search tool for a keyword lookup. Read a symbol instead of "
            "the whole file. Never run an in-place stream edit on a source file.\n"
        )
        self.assertEqual(self._patterns(text), set())

    def test_a_stale_tool_reference_is_reported(self):
        findings = prompt_audit.audit_text(
            "Call tokensafe:ghost_tool first.", path="t.md",
            known_tools={"smart_read_file"}, known_commands=set(),
        )
        stale = [item for item in findings if item["pattern"] == "stale_tool"]
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["severity"], "high")

    def test_a_known_tool_reference_is_clean(self):
        findings = prompt_audit.audit_text(
            "Call tokensafe:smart_read_file with a symbol.", path="t.md",
            known_tools={"smart_read_file"}, known_commands=set(),
        )
        self.assertEqual(findings, [])

    def test_a_stale_command_is_reported(self):
        findings = prompt_audit.audit_text(
            "Run `tokensafe ghostcmd` before a release.", path="t.md",
            known_tools=set(), known_commands={"release"},
        )
        self.assertEqual([item["pattern"] for item in findings], ["stale_command"])


class DuplicateTest(unittest.TestCase):
    def test_the_same_instruction_in_two_files_is_reported(self):
        sentence = ("Use the search tool for keyword lookups and read a symbol instead of "
                    "the whole file whenever the symbol is already known.")
        findings = prompt_audit.duplicate_findings({
            "/a/AGENTS.md": sentence,
            "/b/CLAUDE.md": sentence,
        })
        self.assertEqual({item["pattern"] for item in findings}, {"duplicate_rule_text"})
        self.assertEqual(len(findings), 2)

    def test_a_short_shared_heading_is_not_a_duplicate(self):
        findings = prompt_audit.duplicate_findings({
            "/a/AGENTS.md": "## Tools\nUse them.",
            "/b/CLAUDE.md": "## Tools\nUse them.",
        })
        self.assertEqual(findings, [])


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_prompt_audit_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_project_rule_files_are_discovered(self):
        path = os.path.join(self.tmp, "AGENTS.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("Use the search tool.\n")
        self.assertIn(os.path.abspath(path), prompt_audit.discover(self.tmp))

    def test_audit_paths_counts_tokens_per_file(self):
        path = os.path.join(self.tmp, "AGENTS.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("Double-check your work.\n")
        report = prompt_audit.audit_paths([path], workspace=self.tmp)
        self.assertEqual(len(report["files"]), 1)
        self.assertGreater(report["files"][0]["tokens"], 0)
        self.assertEqual(report["counts"].get("verify_ritual"), 1)
        self.assertIn("findings", report)

    def test_the_render_names_file_and_line(self):
        path = os.path.join(self.tmp, "AGENTS.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("# Rules\nDouble-check your work.\n")
        text = prompt_audit.render(prompt_audit.audit_paths([path], workspace=self.tmp))
        self.assertIn("PROMPT AUDIT", text)
        self.assertIn("AGENTS.md:2", text)
        self.assertIn("verify_ritual", text)


class CliTest(unittest.TestCase):
    def test_doctor_prompt_audit_emits_json(self):
        tmp = tempfile.mkdtemp(prefix="ts_prompt_cli_")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        with open(os.path.join(tmp, "AGENTS.md"), "w", encoding="utf-8") as handle:
            handle.write("IMPORTANT: double-check your work.\n")
        env = dict(os.environ, TOKENSAFE_DATA_DIR=os.path.join(tmp, "data"),
                   TOKENSAFE_DB_PATH=os.path.join(tmp, "metrics.db"),
                   TOKENSAFE_TELEMETRY_DISABLED="1")
        os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
        proc = subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "doctor", "prompt-audit", tmp, "--json"],
            cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertIn("findings", report)
        patterns = {item["pattern"] for item in report["findings"]}
        self.assertIn("verify_ritual", patterns)
        self.assertIn("amplifier", patterns)


class ShippedTextTest(unittest.TestCase):
    """TokenSafe's own rule must pass its own audit.

    A ritual, a reasoning scaffold or a stated-in-advance limit in the text we
    install would cost every user of every host the same calls this audit tells
    them to remove."""

    def test_the_shipped_rule_has_no_ritual_or_scaffold(self):
        from tokensafe.installer import UNIFIED_TOKENSAFE_RULE

        findings = prompt_audit.audit_text(
            UNIFIED_TOKENSAFE_RULE, path="UNIFIED_TOKENSAFE_RULE",
            known_tools=set(), known_commands=set(),
        )
        patterns = {item["pattern"] for item in findings}
        for forbidden in ("verify_ritual", "intermediate_review", "reasoning_scaffold",
                          "fixed_process", "resource_misstatement"):
            self.assertNotIn(forbidden, patterns)
        self.assertEqual(patterns - {"amplifier"}, set())

    def test_the_directives_have_no_ritual_or_scaffold(self):
        from tokensafe.adapter_core import TOKENSAFE_DIRECTIVES

        findings = prompt_audit.audit_text(
            TOKENSAFE_DIRECTIVES, path="TOKENSAFE_DIRECTIVES",
            known_tools=set(), known_commands=set(),
        )
        amplifiers = [item for item in findings if item["pattern"] == "amplifier"]
        # The one allowed booster states an enforced parser constraint (arrays of
        # lines for multi-line hunks); anything beyond it is a booster.
        self.assertLessEqual(len(amplifiers), 2, [i["excerpt"] for i in amplifiers])
        self.assertEqual({i["pattern"] for i in findings} - {"amplifier"}, set())


if __name__ == "__main__":
    unittest.main()
