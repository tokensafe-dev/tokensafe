"""Edit engine defects found by probing: wrong writes, half-written batches, false PASS."""
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import atomic_io, i18n_catalog, verify_cache
from tokensafe.batch_editor import execute_batch_edits
from tokensafe.project_commands import resolve
from tokensafe.syntax_guard import check_syntax

DEAD_PID = 2 ** 22 + 12345


class EditCase(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="ts_edit_stab_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.dir, name)

    def write(self, name, data):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "wb") as handle:
            handle.write(data if isinstance(data, bytes) else data.encode("utf-8"))

    def read(self, name):
        with open(self.path(name), "rb") as handle:
            return handle.read()

    def edit(self, *edits, **kwargs):
        return execute_batch_edits(list(edits), cwd=self.dir, **kwargs)

    def one(self, *hunks, **kwargs):
        return self.edit({"path": "f.txt", "hunks": list(hunks)}, **kwargs)

    def errors(self, result):
        return " ".join([str(result.get("error"))] + [str(f["error"]) for f in result.get("failed_files") or []])


class HunkTest(EditCase):
    def test_bom_survives_a_first_line_edit(self):
        self.write("f.txt", b"\xef\xbb\xbfa\nb\n")
        self.assertTrue(self.one({"start_line": 1, "end_line": 1, "replacement": ["z"]})["success"])
        self.assertEqual(self.read("f.txt"), b"\xef\xbb\xbfz\nb\n")

    def test_an_empty_file_accepts_line_one(self):
        self.write("f.txt", b"")
        self.assertTrue(self.one({"start_line": 1, "end_line": 1, "replacement": ["z"]})["success"])
        self.assertEqual(self.read("f.txt").strip(), b"z")

    def test_string_false_is_false(self):
        self.write("f.txt", "a\na\n")
        self.assertFalse(self.one({"target": "a", "replacement": "b", "replace_all": "false"})["success"])
        self.assertFalse(self.edit({"path": "f.txt", "create": "z", "overwrite": "false"})["success"])
        self.assertEqual(self.read("f.txt"), b"a\na\n")

    def test_null_and_nested_lines_are_refused(self):
        self.write("f.txt", "a\n")
        for bad in (["x", None], [["x", "y"]]):
            self.assertFalse(self.one({"target": "a", "replacement": bad})["success"], bad)
        self.assertEqual(self.read("f.txt"), b"a\n")

    def test_every_failing_hunk_is_reported_at_once(self):
        self.write("f.txt", "a\nb\n")
        result = self.one(*[{"target": t, "replacement": "x"} for t in ("missing one", "missing two")])
        self.assertFalse(result["success"])
        self.assertIn("Hunk #2 failed", self.errors(result))

    def test_hunks_after_create_in_the_same_call(self):
        result = self.edit({"path": "f.txt", "create": "a\nb\nc\n"},
                           {"path": "f.txt", "hunks": [{"start_line": 2, "end_line": 2, "replacement": ["Z"]}]},
                           read_coverage=lambda *_args: ([], 1))
        self.assertTrue(result["success"], result)
        self.assertEqual(self.read("f.txt"), b"a\nZ\nc\n")

    def test_line_numbers_ignore_form_feed_and_unicode_separators(self):
        self.write("f.txt", "a\x0cb\u2028c\x85d\ntwo\nthree\n")
        self.assertTrue(self.one({"start_line": 2, "end_line": 2, "replacement": ["TWO"]})["success"])
        self.assertEqual(self.read("f.txt").decode(), "a\x0cb\u2028c\x85d\nTWO\nthree\n")


class AtomicityTest(EditCase):
    def setUp(self):
        super().setUp()
        self.home = tempfile.mkdtemp(prefix="ts_edit_home_")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        patcher = patch("tokensafe.oumv_home.tokensafe_home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_failed_batch_leaves_no_new_directories(self):
        os.makedirs(self.path("sub"))
        result = self.edit({"path": "n1/n2/x", "create": "x"},
                           {"path": "sub", "create": "x", "overwrite": True})
        self.assertFalse(result["success"])
        self.assertEqual(os.listdir(self.dir), ["sub"])

    def _crashed_batch(self, committed):
        """Two files staged and journalled, `committed` of them renamed, then a dead process."""
        renames = []
        for name in ("a", "b"):
            self.write(name, "old\n")
            renames.append((atomic_io.stage_write(self.path(name), b"new\n", None), self.path(name)))
        journal = atomic_io.open_journal(renames)
        with open(journal, encoding="utf-8") as handle:
            data = json.load(handle)
        data["pid"] = DEAD_PID
        with open(journal, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        for tmp, target in renames[:committed]:
            atomic_io.commit_staged(tmp, target)

    def test_a_half_written_batch_is_finished(self):
        self._crashed_batch(1)
        atomic_io.recover_journals()
        self.assertEqual([self.read("a"), self.read("b")], [b"new\n", b"new\n"])
        self.assertEqual(sorted(os.listdir(self.dir)), ["a", "b"])

    def test_a_batch_that_never_started_or_was_reverted_is_dropped(self):
        for committed in (0, 1):
            self._crashed_batch(committed)
            self.write("a", "old\n")
            atomic_io.recover_journals()
            self.assertEqual([self.read("a"), self.read("b")], [b"old\n", b"old\n"])
            self.assertEqual(sorted(os.listdir(self.dir)), ["a", "b"])

    def test_a_file_changed_by_someone_else_is_left_alone(self):
        self._crashed_batch(1)
        self.write("b", "mine\n")
        atomic_io.recover_journals()
        self.assertEqual(self.read("b"), b"mine\n")


class VerdictReuseTest(EditCase):
    def test_an_unverified_breaking_edit_ends_the_reuse_of_a_pass(self):
        self.write("m.py", "# c\nV = 1\n")
        self.write("n.py", "W = 1\n")
        self.write("test_m.py", "import unittest, m, n\n\n\nclass T(unittest.TestCase):\n"
                                "    def test_a(self):\n        self.assertEqual((m.V, n.W), (1, 1))\n")

        def change(name, old, new, verify="python3 -m unittest test_m"):
            return self.edit({"path": name, "hunks": [{"target": old, "replacement": new}]}, verify=verify)

        self.assertTrue(change("m.py", "# c", "# d")["verify"]["passed"])
        # Another length: Python reuses n.py's bytecode while its size and mtime second match.
        change("n.py", "W = 1", "W = 22", verify=None)
        self.assertFalse(change("m.py", "# d", "# e")["verify"]["passed"])

    def test_code_that_looks_like_a_comment_is_code(self):
        for path, before, after in (
            ("a.ts", 'const u = "https://a.com"\n', 'const u = "https://b.com"\n'),
            ("a.ts", 'const u = "a  b"\n', 'const u = "a b"\n'),
            ("a.yaml", "a:\n  b: 1\nc: 2\n", "a:\n  b: 1\n  c: 2\n"),
            ("a.go", "//go:build linux\npackage a\n", "//go:build windows\npackage a\n"),
            ("a.ts", "// @ts-ignore\nf()\n", "f()\n"),
            ("a.py", "x = 1  # type: ignore\n", "x = 1\n"),
            ("a.py", 'def f():\n    """>>> f()\n    1"""\n', 'def f():\n    """>>> f()\n    2"""\n'),
        ):
            self.assertFalse(verify_cache.is_semantically_unchanged(path, before, after), (path, before))
        self.assertTrue(verify_cache.is_semantically_unchanged("a.ts", "f() // one\n", "f() // two\n"))


class NeighbourTest(EditCase):
    @unittest.skipUnless(shutil.which("node"), "node")
    def test_jsx_in_a_js_file_is_not_a_syntax_error(self):
        source = "const A = () => <div>{1}</div>;\nmodule.exports = A;\n"
        self.assertNotEqual(check_syntax(self.path("b.js"), source)["status"], "failed")
        broken = check_syntax(self.path("c.js"), "let a = 1;\nfunction f( {\n")
        self.assertEqual(broken["status"], "failed")
        self.assertRegex(broken["error"], r"^line \d+: SyntaxError")

    def test_npm_placeholder_script_is_not_a_suite(self):
        self.write("package.json", json.dumps(
            {"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
        found = resolve(self.dir)
        self.assertNotIn("npm", " ".join(getattr(found, "argv", None) or []))

    def test_go_test_skips_directories_without_go_files(self):
        self.write("go.mod", "module m\n\ngo 1.20\n")
        self.write("docs/a.md", "x\n")
        self.write("p/p.go", "package p\n")
        argv = resolve(self.dir, files=["docs/a.md", "p/p.go"]).argv
        self.assertIn("./p", " ".join(argv))
        self.assertNotIn("docs", " ".join(argv))

    def test_catalog_apply_refuses_a_file_that_is_not_utf8(self):
        self.write("messages/en/a.ts", "export default {\n  a: 'x',\n  b: 'y',\n}\n")
        source = b"export default {\n  a: 'x',\n  b: 'M\xfcll',\n}\n"
        self.write("messages/de/a.ts", source)
        i18n_catalog.clear_cache()
        result = i18n_catalog.apply(self.path("messages"), "de", {"a": "neu"})
        self.assertEqual(self.read("messages/de/a.ts"), source)
        self.assertFalse(result["written_files"])

    def test_catalog_apply_keeps_crlf_and_mode(self):
        self.write("messages/en/a.ts", "export default {\n  a: 'x',\n}\n")
        self.write("messages/de/a.ts", b"export default {\r\n  a: 'x',\r\n}\r\n")
        os.chmod(self.path("messages/de/a.ts"), 0o640)
        i18n_catalog.clear_cache()
        i18n_catalog.apply(self.path("messages"), "de", {"a": "neu"})
        self.assertEqual(self.read("messages/de/a.ts"), b"export default {\r\n  a: 'neu',\r\n}\r\n")
        self.assertEqual(os.stat(self.path("messages/de/a.ts")).st_mode & 0o777, 0o640)


if __name__ == "__main__":
    unittest.main()
