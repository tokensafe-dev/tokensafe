"""Phase 5 tests: JSON tabular reducer, DOM/a11y compactor, compiler/CI log grouping & mcp_proxy wiring."""
import json
import unittest

from tokensafe.format_parsers.compiler_errors import CompilerErrorCompactor
from tokensafe.format_parsers.dom_compactor import DomCompactor
from tokensafe.format_parsers.json_tabular import JsonTabularReducer
from tokensafe.mcp_proxy import fold_tool_text
from tokensafe.stash import retrieve_block
from tokensafe.tokenizer import count_tokens


class TestPhase5NonCodeReducers(unittest.TestCase):
    def test_json_tabular_reducer_github_issues_and_restore(self):
        issues = [
            {
                "number": 100 + i,
                "title": f"Fix issue number {i} in subsystem",
                "state": "open",
                "user": {"login": f"dev{i % 3}", "type": "User"},
                "milestone": None,
                "assignee": None,
            }
            for i in range(40)
        ]
        raw = json.dumps({"total_count": 40, "items": issues}, indent=2)
        out, ok = JsonTabularReducer.reduce(raw)
        self.assertTrue(ok)
        self.assertIn("TokenSafe JSON Table", out)
        self.assertIn("user.login", out)
        self.assertIn("omitted empty cols", out)
        self.assertLess(count_tokens(out), count_tokens(raw) * 0.40)
        self.assertEqual(retrieve_block(out), raw)

    def test_dom_compactor_playwright_a11y_snapshot(self):
        lines = ["- RootWebArea \"App\":"]
        for i in range(6):
            lines.append(f"  - generic [ref=w{i}]:")
        for i in range(50):
            lines.append(f"  - listitem [ref=e{i}]: Item row {i} with status active")
        lines.append("  - button [ref=submit]: Save")
        raw = "\n".join(lines)
        out, ok = DomCompactor.reduce(raw)
        self.assertTrue(ok)
        self.assertIn("similar listitem items folded", out)
        self.assertIn("button [ref=submit]: Save", out)
        self.assertLess(count_tokens(out), count_tokens(raw) * 0.35)
        self.assertEqual(retrieve_block(out), raw)

    def test_compiler_linter_and_ci_compactor(self):
        ruff_lines = [f"src/mod_{i}.py:{i+1}:5: F401 'os' imported but unused" for i in range(25)]
        ruff_lines += [f"src/api_{i}.py:{i+1}:1: E501 line too long" for i in range(15)]
        raw_ruff = "\n".join(ruff_lines)
        out, ok = CompilerErrorCompactor.compact_linter_and_build(raw_ruff)
        self.assertTrue(ok)
        self.assertIn("[F401]", out)
        self.assertIn("[E501]", out)
        # Every place stays listed; the old 0.45 was met by hiding 36 of the 40.
        self.assertIn("mod_24.py:25:5", out)
        self.assertLess(count_tokens(out), count_tokens(raw_ruff) * 0.65)

        ci_lines = [f"2026-12-25T10:00:{i%60:02d}.123Z CACHED [builder {i}/30] COPY . ." for i in range(40)]
        ci_lines.append("2026-12-25T10:01:05.000Z ##[error]Process completed with exit code 1.")
        raw_ci = "\n".join(ci_lines)
        out_ci, ok_ci = CompilerErrorCompactor.compact_linter_and_build(raw_ci)
        self.assertTrue(ok_ci)
        self.assertIn("##[error]", out_ci)
        self.assertLess(count_tokens(out_ci), count_tokens(raw_ci) * 0.30)

    def test_mcp_proxy_uses_json_tabular_reducer(self):
        rows = [{"id": i, "name": f"widget_{i}", "status": "active", "owner": "team-a"} for i in range(30)]
        raw = json.dumps(rows, indent=2)
        out, folded = fold_tool_text(raw, tool_name="github.list")
        self.assertTrue(folded)
        self.assertIn("TokenSafe JSON Table", out)


if __name__ == "__main__":
    unittest.main()
