"""Regression tests for review findings: fake PASS compaction, Codex config
clobbering and qualified-symbol resolution in OUMV mutate."""
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.installer import AgentInstaller
from tokensafe.oumv_gateway import OUMVGateway


class TestNoFakePassVerdict(unittest.TestCase):
    def test_plain_output_is_not_rewritten_as_pass(self):
        # `wc -l tests/*`: >12 lines, >400 chars, no runner summary, no exit code.
        raw = "\n".join(f"  {i * 7} tests/test_mod_{i}.py" for i in range(40)) + "\n  9999 total\n"
        response = {"stdout": raw, "stderr": "", "interrupted": False, "isImage": False}
        self.assertIsNone(CommandSanitizer.compact_tool_output("Bash", response))
        self.assertEqual(CommandSanitizer.compact_test_output(raw, 0), raw)

    def test_env_lines_are_not_go_or_unittest_passes(self):
        raw = "PASSWORD_MIN=8\nOKTA_DOMAIN=example.okta.com\nDEBUG=1\n"
        self.assertEqual(CommandSanitizer.compact_test_output(raw, 0), raw)

    def test_real_runner_summaries_still_compact(self):
        unittest_out = "." * 50 + "\n" + "-" * 70 + "\nRan 50 tests in 1.234s\n\nOK (skipped=2)\n"
        self.assertEqual(
            CommandSanitizer.compact_test_output(unittest_out, 0),
            "PASS: Ran 50 tests in 1.234s (OK (skipped=2))",
        )
        go_out = "=== RUN   TestA\n--- PASS: TestA (0.00s)\nPASS\nok  \texample.com/pkg\t0.012s\n"
        self.assertTrue(CommandSanitizer.compact_test_output(go_out, 0).startswith("PASS: ok  \t"))

    def test_lowercase_compiler_errors_are_not_treated_as_clean(self):
        raw = "\n".join(
            f"src/file{i}.ts({i},5): error TS2322: Type 'string' is not assignable to type 'number'."
            for i in range(30)
        ) + "\nFound 30 errors in 30 files.\n"
        result = CommandSanitizer.compact_tool_output("Bash", {"stdout": raw, "stderr": ""})
        if result is not None:
            self.assertNotIn("PASS", result[0])
            self.assertIn("error TS2322", result[0])


class TestCodexSectionKeepsUserTables(unittest.TestCase):
    CONFIG = (
        '[model]\nname = "o4"\n\n'
        '[mcp_servers.tokensafe]\ncommand = "python3"\n'
        'args = [\n  "/opt/tokensafe/src/mcp_server.py",\n]\n'
        '["/old/tokensafe/mcp_server.py"]\n\n'
        '[projects."/Users/me/repo"]\ntrust_level = "trusted"\n\n'
        "[projects.'C:\\work\\app']\ntrust_level = \"trusted\"\n\n"
        '[[profiles.fast]]\nmodel = "o4-mini"\n'
    )

    def test_removing_the_section_keeps_following_tables(self):
        out = AgentInstaller._CODEX_SECTION_RE.sub("", self.CONFIG)
        self.assertNotIn("mcp_servers.tokensafe", out)
        self.assertNotIn("/old/tokensafe/mcp_server.py", out)
        self.assertIn('[projects."/Users/me/repo"]', out)
        self.assertIn("[projects.'C:\\work\\app']", out)
        self.assertIn("[[profiles.fast]]", out)
        self.assertIn('[model]\nname = "o4"', out)


class TestQualifiedSymbolResolution(unittest.TestCase):
    SOURCE = (
        "class UserService:\n"
        "    def save(self):\n"
        "        return 1\n"
        "\n"
        "class OrderRepo:\n"
        "    def save(self):\n"
        "        return 2\n"
        "\n"
        "def autosave():\n"
        "    pass\n"
    )

    def setUp(self):
        self.ws = tempfile.mkdtemp()
        with open(os.path.join(self.ws, "svc.py"), "w", encoding="utf-8") as fh:
            fh.write(self.SOURCE)

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def _range(self, symbol):
        return OUMVGateway._resolve_symbol_range(self.ws, "svc.py", symbol)

    def test_qualified_method_resolves_to_its_own_class(self):
        self.assertEqual(self._range("UserService.save"), (2, 3))
        self.assertEqual(self._range("OrderRepo.save"), (6, 7))
        self.assertEqual(self._range("OrderRepo::save"), (6, 7))

    def test_ambiguous_bare_name_is_refused(self):
        self.assertIsNone(self._range("save"))

    def test_no_suffix_fallback_to_another_function(self):
        self.assertIsNone(self._range("Missing.save_all"))
        self.assertEqual(self._range("autosave"), (9, 10))
        self.assertIsNone(self._range("ave"))

    def test_unique_bare_name_still_resolves(self):
        self.assertEqual(self._range("AutoSave"), (9, 10))


if __name__ == "__main__":
    unittest.main()
