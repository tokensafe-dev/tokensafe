"""Regressions: relative paths must resolve against the explicit cwd/root, never `/`.

Observed in one session with the MCP server spawned by a GUI host (process cwd
`/`) and a session root that pointed at another repository:

* ``scoped_search(cwd=<repo>, path="tokensafe/batch_search.py", mode="regex")``
  answered ``path ... does not exist (resolved to '/tokensafe/batch_search.py'
  from '<repo>')``: a single-FILE ``path`` was joined to ``cwd`` only when the
  join was a directory, otherwise it fell back to the process cwd.
* ``smart_read_file(targets=[{path: "tokensafe/batch_search.py", ...}],
  root=<repo>)`` answered ``File(s) not found: /tokensafe/batch_search.py``:
  the ``targets`` bundle ignored ``root``/``cwd`` and joined against the
  session root, then the process cwd.

The same calls with a directory ``path`` ("tokensafe", "tests") worked, which is
why the failure looked intermittent.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe.workspace_roots import reset_roots, resolve_input_path


SOURCE = (
    "def _run_rg_query(pattern, path):\n"
    "    return [pattern, path]\n"
    "\n"
    "\n"
    "def other():\n"
    "    return 1\n"
)


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _text(res):
    return "".join(part.get("text", "") for part in (res or {}).get("content") or [])


class _RepoFixture(unittest.TestCase):
    """A repo, a foreign session root, and a server whose process cwd is `/`."""

    session_root = "foreign"

    def setUp(self):
        self.repo = os.path.realpath(tempfile.mkdtemp(prefix="ts_ergo_repo_"))
        self.foreign = os.path.realpath(tempfile.mkdtemp(prefix="ts_ergo_other_"))
        self.data = tempfile.mkdtemp(prefix="ts_ergo_data_")
        for d in (self.repo, self.foreign, self.data):
            self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        _write(os.path.join(self.repo, "tokensafe", "__init__.py"), "")
        _write(os.path.join(self.repo, "tokensafe", "batch_search.py"), SOURCE)
        _write(os.path.join(self.repo, "tests", "test_batch_search.py"), "import unittest\n")
        _write(os.path.join(self.foreign, "README.md"), "other repo\n")

        old_cwd = os.getcwd()
        os.chdir("/")
        self.addCleanup(os.chdir, old_cwd)
        reset_roots([])
        self.addCleanup(reset_roots, [])

        root = {"foreign": self.foreign, "slash": "/", "empty": None}[self.session_root]
        for p in (
            patch.object(mcp, "_workspace_root", return_value=root),
            patch.object(mcp, "_mcp_session_id", return_value="ergo-regress"),
            patch.dict(os.environ, {
                "TOKENSAFE_DATA_DIR": self.data,
                "TOKENSAFE_DB_PATH": os.path.join(self.data, "metrics.db"),
            }),
        ):
            p.start()
            self.addCleanup(p.stop)


class TestScopedSearchRelativeFile(_RepoFixture):
    def _search(self, path, **extra):
        args = {"cwd": self.repo, "path": path, "mode": "regex", "query": r"def _run_rg_query"}
        args.update(extra)
        return mcp.handle_tool_call("scoped_search", args)

    def test_single_file_path_resolves_against_cwd(self):
        res = self._search("tokensafe/batch_search.py")
        text = _text(res)
        self.assertFalse(res.get("isError"), text)
        self.assertNotIn("/tokensafe/batch_search.py' from", text)
        self.assertIn("batch_search.py", text)
        self.assertIn("_run_rg_query", text)

    def test_root_alias_resolves_a_single_file_too(self):
        res = mcp.handle_tool_call("scoped_search", {
            "root": self.repo, "path": "tokensafe/batch_search.py",
            "mode": "regex", "query": r"def _run_rg_query",
        })
        self.assertFalse(res.get("isError"), _text(res))
        self.assertIn("_run_rg_query", _text(res))

    def test_directory_path_still_works(self):
        for sub in ("tokensafe", "tests"):
            res = self._search(sub, query=r"def _run_rg_query|import unittest")
            self.assertFalse(res.get("isError"), _text(res))

    def test_missing_file_names_the_cwd_base_not_slash(self):
        res = self._search("tokensafe/nope.py")
        text = _text(res)
        self.assertTrue(res.get("isError"), text)
        self.assertIn(os.path.join(self.repo, "tokensafe", "nope.py"), text)
        self.assertIn(f"from '{self.repo}'", text)
        self.assertNotIn("'/tokensafe/nope.py'", text)


class TestScopedSearchSlashSessionRoot(TestScopedSearchRelativeFile):
    session_root = "slash"


class TestScopedSearchEmptySessionRoot(TestScopedSearchRelativeFile):
    session_root = "empty"


class TestScopedSearchCwdWithoutPath(_RepoFixture):
    """`cwd`/`root` with no `path` must search that repo, not the session root.

    Single mode resolved its root through `_resolve_project_root`, which never
    reads `cwd`, so the search ran in the session root (another repo).
    """

    def setUp(self):
        super().setUp()
        # The same marker in the foreign session root: a search in the wrong
        # root finds `foreign_only.py` instead of the repo's file.
        _write(os.path.join(self.foreign, "foreign_only.py"), "def _run_rg_query():\n    pass\n")

    def _assert_repo_hit(self, res):
        text = _text(res)
        self.assertFalse(res.get("isError"), text)
        self.assertIn("batch_search.py", text)
        self.assertNotIn("foreign_only.py", text)
        self.assertNotIn(self.foreign, text)

    def test_single_mode_cwd_wins_over_session_root(self):
        for mode in (None, "text", "regex"):
            args = {"cwd": self.repo, "query": "def _run_rg_query"}
            if mode:
                args["mode"] = mode
            with self.subTest(mode=mode):
                self._assert_repo_hit(mcp.handle_tool_call("scoped_search", args))

    def test_single_mode_root_wins_over_session_root(self):
        self._assert_repo_hit(mcp.handle_tool_call(
            "scoped_search", {"root": self.repo, "query": "def _run_rg_query", "mode": "text"}
        ))

    def test_glob_mode_root_wins_over_session_root(self):
        res = mcp.handle_tool_call("scoped_search", {"root": self.repo, "query": "*.py", "mode": "glob"})
        self._assert_repo_hit(res)

    def test_batch_mode_cwd_wins_over_session_root(self):
        for key in ("cwd", "root"):
            with self.subTest(key=key):
                res = mcp.handle_tool_call("scoped_search", {
                    key: self.repo,
                    "queries": [{"pattern": "def _run_rg_query"}, {"pattern": "import unittest", "path": "tests"}],
                })
                self._assert_repo_hit(res)
                self.assertIn("test_batch_search.py", _text(res))

    def test_without_cwd_the_session_root_is_still_used(self):
        if self.session_root != "foreign":
            self.skipTest("needs a real session root")
        res = mcp.handle_tool_call("scoped_search", {"query": "def _run_rg_query", "mode": "text"})
        text = _text(res)
        self.assertFalse(res.get("isError"), text)
        self.assertIn("foreign_only.py", text)


class TestScopedSearchCwdWithoutPathSlashRoot(TestScopedSearchCwdWithoutPath):
    session_root = "slash"


class TestSmartReadTargetsHonourRoot(_RepoFixture):
    def test_targets_resolve_against_root(self):
        res = mcp.handle_tool_call("smart_read_file", {
            "targets": [
                {"path": "tokensafe/batch_search.py", "symbol": "_run_rg_query"},
                {"path": "tests/test_batch_search.py"},
            ],
            "root": self.repo,
        })
        text = _text(res)
        self.assertFalse(res.get("isError"), text)
        self.assertNotIn("File(s) not found", text)
        self.assertIn("_run_rg_query", text)

    def test_targets_resolve_against_cwd(self):
        res = mcp.handle_tool_call("smart_read_file", {
            "targets": [{"path": "tokensafe/batch_search.py", "symbol": "_run_rg_query"}],
            "cwd": self.repo,
        })
        self.assertFalse(res.get("isError"), _text(res))
        self.assertIn("_run_rg_query", _text(res))

    def test_missing_target_names_the_root_it_tried(self):
        res = mcp.handle_tool_call("smart_read_file", {
            "targets": [{"path": "tokensafe/missing.py", "symbol": "x"}],
            "root": self.repo,
        })
        text = _text(res)
        self.assertTrue(res.get("isError"), text)
        self.assertIn("tokensafe/missing.py", text)
        self.assertIn(self.repo, text)
        self.assertNotIn("/tokensafe/missing.py,", text + ",")

    def test_single_path_read_prefers_root_over_foreign_session_root(self):
        res = mcp.handle_tool_call("smart_read_file", {
            "path": "tokensafe/batch_search.py",
            "symbol": "_run_rg_query",
            "root": self.repo,
        })
        self.assertFalse(res.get("isError"), _text(res))
        self.assertIn("_run_rg_query", _text(res))


class TestSmartReadTargetsSlashSessionRoot(TestSmartReadTargetsHonourRoot):
    session_root = "slash"


class TestResolverNeverUsesSlash(unittest.TestCase):
    def setUp(self):
        self.repo = os.path.realpath(tempfile.mkdtemp(prefix="ts_ergo_res_"))
        self.other = os.path.realpath(tempfile.mkdtemp(prefix="ts_ergo_res_other_"))
        for d in (self.repo, self.other):
            self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        _write(os.path.join(self.repo, "pkg", "mod.py"), "X = 1\n")
        _write(os.path.join(self.other, "pkg", "mod.py"), "X = 2\n")
        old_cwd = os.getcwd()
        os.chdir("/")
        self.addCleanup(os.chdir, old_cwd)
        reset_roots([])
        self.addCleanup(reset_roots, [])

    def test_explicit_base_wins_over_session_root(self):
        resolved, meta, err = resolve_input_path("pkg/mod.py", base=[self.repo, self.other])
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.join(self.repo, "pkg", "mod.py"))
        self.assertEqual(meta["resolvedAgainst"], self.repo)

    def test_session_root_is_the_fallback(self):
        resolved, _meta, err = resolve_input_path("pkg/mod.py", base=["", self.other])
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.join(self.other, "pkg", "mod.py"))

    def test_empty_or_slash_base_never_wins(self):
        for bases in (["/", self.repo], [None, self.repo], ["", "/", self.repo]):
            resolved, _meta, err = resolve_input_path("pkg/mod.py", base=bases)
            self.assertIsNone(err, bases)
            self.assertEqual(resolved, os.path.join(self.repo, "pkg", "mod.py"), bases)

    def test_process_cwd_slash_is_not_a_base(self):
        # `etc` exists under `/`; it must not resolve there via the process cwd.
        resolved, meta, err = resolve_input_path("etc", base=self.repo)
        self.assertIsNone(resolved)
        self.assertIn(self.repo, err or "")
        self.assertNotIn("'/'", err or "")

    def test_file_uri_root_is_accepted(self):
        resolved, _meta, err = resolve_input_path("pkg/mod.py", base="file://" + self.repo)
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.join(self.repo, "pkg", "mod.py"))


if __name__ == "__main__":
    unittest.main()
