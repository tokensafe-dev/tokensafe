"""Every rewrite has a name, and `guard explain` can say which one fired.

The names are an interface: a user reports one in a bug, and `guard explain`
prints them. So the load-bearing test here is the source scan — a new rewrite
whose sentence is not in `CommandSanitizer.RULES` ships `unnamed`, and this
suite turns red instead of letting it reach a user anonymous.
"""

import json
import os
import re
import unittest
from unittest.mock import patch

from tokensafe.command_sanitizer import CommandSanitizer

_MODULE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "tokensafe",
    "command_sanitizer.py",
)

# The shape the optimizer uses for a rewrite: (new_stage, tokens_saved, reason)
# plus the `return (None, 0, "")` no-op cases, which carry no reason.
_REASON_LITERAL_RE = re.compile(r"return\s*\(?[^\n]*?,\s*\d+,\s*['\"]([^'\"]{4,120})['\"]")


def _reason_literals():
    with open(_MODULE_PATH, "r", encoding="utf-8") as handle:
        source = handle.read()
    return sorted({match.group(1) for match in _REASON_LITERAL_RE.finditer(source)})


class TestEveryRewriteIsNamed(unittest.TestCase):
    def test_source_scan_found_the_reasons(self):
        # A regex that silently stopped matching would make the assertion below
        # vacuous, so the scan itself is checked against the expected order of
        # magnitude.
        self.assertGreater(len(_reason_literals()), 15)

    def test_every_reason_literal_is_registered(self):
        unnamed = [reason for reason in _reason_literals() if reason not in CommandSanitizer.RULES]
        self.assertEqual(unnamed, [], "rewrites without a registered rule name")

    def test_rule_names_are_unique(self):
        names = [entry[0] for entry in CommandSanitizer.RULES.values()]
        self.assertEqual(len(names), len(set(names)), "two rules share a name")

    def test_rule_names_are_lowercase_kebab(self):
        for name, _group in CommandSanitizer.RULES.values():
            self.assertRegex(name, r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

    def test_unknown_reason_is_visibly_unnamed(self):
        self.assertEqual(CommandSanitizer.rule_name("some future rewrite"), "unnamed")


class TestExplain(unittest.TestCase):
    def test_explain_names_the_rule_and_the_rewrite(self):
        report = CommandSanitizer.explain("git status")
        self.assertTrue(report["changed"])
        self.assertEqual([rule["name"] for rule in report["rules"]], ["git-status-compact"])
        self.assertIn("--porcelain", report["rewritten"])
        self.assertGreater(report["tokens_saved"], 0)

    def test_explain_matches_sanitize_byte_for_byte(self):
        command = "git log"
        rewritten, saved, reason = CommandSanitizer.sanitize(command)
        report = CommandSanitizer.explain(command)
        self.assertEqual(report["rewritten"], rewritten)
        self.assertEqual(report["tokens_saved"], saved)
        self.assertEqual([rule["detail"] for rule in report["rules"]],
                         [part for part in reason.split("; ") if part])

    def test_no_rewrite_reports_nothing_changed(self):
        report = CommandSanitizer.explain("git status --porcelain | head -n 200")
        self.assertFalse(report["changed"])
        self.assertEqual(report["rules"], [])

    def test_disabled_policy_reports_no_rules(self):
        with patch.dict(os.environ, {"TOKENSAFE_SANITIZE_DISABLE": "1"}):
            report = CommandSanitizer.explain("git status")
        self.assertFalse(report["changed"])
        self.assertEqual(report["rules"], [])
        self.assertFalse(report["policy"]["enabled"])

    def test_explain_names_the_test_runner(self):
        self.assertEqual(CommandSanitizer.explain("cd api && pytest -q")["is_test_command"], "pytest")
        self.assertIsNone(CommandSanitizer.explain("cat run.log")["is_test_command"])


class TestGuardExplainCli(unittest.TestCase):
    def _run(self, argv):
        from tokensafe import cli

        with patch("builtins.print") as mock_print:
            with self.assertRaises(SystemExit) as exit_info:
                cli.main(argv)
        printed = "".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)
        return exit_info.exception.code, printed

    def test_cli_json_carries_the_rule_names(self):
        code, printed = self._run(["guard", "explain", "git status", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(printed)
        self.assertEqual([rule["name"] for rule in payload["rewrite"]["rules"]], ["git-status-compact"])

    def test_cli_prints_the_rule_name_and_the_form_that_runs(self):
        code, printed = self._run(["guard", "explain", "git status"])
        self.assertEqual(code, 0)
        self.assertIn("git-status-compact", printed)
        self.assertIn("Runs as", printed)


if __name__ == "__main__":
    unittest.main()
