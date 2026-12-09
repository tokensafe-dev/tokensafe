"""
Unit tests for the out-of-the-box syntax guard (tokensafe/syntax_guard.py).
Verifies pre-flight validation of direct workspace edits: broken code is
rejected before persistence, unknown languages are honestly reported as
"skipped" (never implied as validated).
"""

import importlib.util
import shutil
import unittest

from tokensafe.syntax_guard import check_syntax


class TestSyntaxGuard(unittest.TestCase):

    def test_valid_python_passes(self):
        res = check_syntax("/tmp/app.py", "def hello():\n    return 'world'\n")
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["tool"], "python-ast")

    def test_broken_python_fails_with_line_info(self):
        res = check_syntax("/tmp/app.py", "def hello(:\n    return 1\n")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["tool"], "python-ast")
        self.assertIn("line", res["error"])

    def test_python_unicode_syntax_error(self):
        res = check_syntax("/tmp/app.py", "x = 'unclosed\n")
        self.assertEqual(res["status"], "failed")

    def test_unknown_extension_is_skipped_honestly(self):
        for ext in (".vue", ".txt", ".exotic", ""):
            res = check_syntax(f"/tmp/file{ext}", "any content")
            self.assertEqual(res["status"], "skipped", ext)
            self.assertIn("no syntax checker", res["error"])

    def test_tree_sitter_languages_are_checked_or_honestly_skipped(self):
        from tokensafe.treesitter_backend import TreeSitterBackend
        cases = {
            ".tsx": "const App = () => <div>;",
            ".ts": "const x: = 1;",
            ".go": "package main\nfunc main( {",
        }
        for ext, content in cases.items():
            res = check_syntax(f"/tmp/file{ext}", content)
            if TreeSitterBackend.supports_ext(ext):
                self.assertEqual(res["status"], "failed", ext)
                self.assertEqual(res["tool"], "tree-sitter")
                self.assertIn("line", res["error"])
            else:
                self.assertEqual(res["status"], "skipped", ext)
                self.assertIn("tree-sitter", res["error"])

    @unittest.skipUnless(
        importlib.util.find_spec("tree_sitter_typescript") is not None,
        "tree-sitter-typescript is required for the TSX gate",
    )
    def test_valid_tsx_passes_tree_sitter(self):
        res = check_syntax("/tmp/app.tsx", "const App = () => <div>hi</div>;\n")
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["tool"], "tree-sitter")

    def test_missing_file_extension_is_skipped(self):
        res = check_syntax("/tmp/noext", "x = 1")
        self.assertEqual(res["status"], "skipped")

    @unittest.skipUnless(shutil.which("node"), "node is required for JS syntax checks")
    def test_valid_javascript_passes_node_check(self):
        res = check_syntax("/tmp/app.js", "function hello() { return 42; }\n")
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["tool"], "node --check")

    @unittest.skipUnless(shutil.which("node"), "node is required for JS syntax checks")
    def test_broken_javascript_fails_node_check(self):
        res = check_syntax("/tmp/app.js", "function hello( { return 42; }\n")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["tool"], "node --check")
        self.assertTrue(res["error"])

    @unittest.skipUnless(
        importlib.util.find_spec("tree_sitter_typescript") is not None,
        "tree-sitter-typescript is required for the batch gate",
    )
    def test_batch_editor_rejects_broken_tsx_before_write(self):
        import os
        import tempfile
        from tokensafe.batch_editor import execute_batch_edits
        with tempfile.TemporaryDirectory() as workdir:
            target = os.path.join(workdir, "app.tsx")
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("const App = () => <div>hi</div>;\n")
            result = execute_batch_edits(
                edits=[{
                    "path": "app.tsx",
                    "hunks": [{
                        "start_line": 1,
                        "end_line": 1,
                        "replacement": ["const App = () => <div>;"],
                    }],
                }],
                cwd=workdir,
                verify=None,
            )
            self.assertFalse(result["success"])
            self.assertIn("Syntax check failed", result["failed_files"][0]["error"])
            with open(target, "r", encoding="utf-8") as handle:
                self.assertIn("</div>", handle.read())

    def test_guard_never_raises(self):
        # Pathological inputs must return a status, never raise
        for content in ("", "\x00\x01", "def f(:", "€" * 100):
            res = check_syntax("/tmp/x.py", content)
            self.assertIn(res["status"], ("passed", "failed", "skipped"))


if __name__ == "__main__":
    unittest.main()
