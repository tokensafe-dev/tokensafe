"""Regression tests for three performance fixes that must not change results.

1. ``CodeGraph`` name/suffix index: ``_match_target_keys`` and
   ``_resolve_callee_keys`` return exactly what the old full scan returned,
   and the index never goes stale across register/purge/fork/adopt/load.
2. Newline-offset line lookups equal ``text[:pos].count("\\n") + 1``.
3. The line corpus deletes by rowid span, migrates v1 indexes, and the
   ``edges`` table is updated per changed source instead of rewritten.
"""

import os
import random
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from tokensafe import context_index as ci
from tokensafe.batch_editor import _target_occurrence_lines
from tokensafe.context_index import ContextIndex
from tokensafe.format_parsers import i18n_strings
from tokensafe.fts_index import CodeFTSIndex
from tokensafe.graph_engine import (
    CodeGraph,
    CodeSymbol,
    _changed_edge_sources,
    _line_at,
    _newline_offsets,
)
from tokensafe.slicer import ToolSlicer


# ---------------------------------------------------------------- references
def _ref_match_target_keys(graph, target_symbol, target_file=None):
    """The pre-index implementation, verbatim."""
    if target_symbol in graph.symbols:
        return [target_symbol]
    norm_target = target_symbol.replace(".", "::")
    candidates = []
    for k, sym in graph.symbols.items():
        if sym.name == target_symbol or k.endswith(f"::{target_symbol}") or k.endswith(f"::{norm_target}"):
            candidates.append(k)
    if target_file:
        in_file = [k for k in candidates if k.startswith(f"{target_file}::")]
        if in_file:
            return in_file
    return candidates


def _ref_resolve_callee_keys(graph, callee_name, caller_file):
    imported_files = {
        t[5:] for t in graph.edges.get(f"file:{caller_file}", set()) if t.startswith("file:")
    }
    same_file, imported, others = [], [], []
    for k, sym in graph.symbols.items():
        if sym.name == callee_name or k.endswith(f"::{callee_name}"):
            if sym.file_path == caller_file:
                same_file.append(k)
            elif sym.file_path in imported_files:
                imported.append(k)
            else:
                others.append(k)
    if same_file or imported:
        return same_file + imported
    return others if len(others) <= 3 else []


def _add(graph, key, name, path):
    graph.file_symbols.setdefault(path, [])
    graph._register_symbol(path, f"file:{path}", CodeSymbol(name, "function", path, 1, 2), key)


class TestSymbolNameIndex(unittest.TestCase):
    FILES = ["a.py", "b.py", "pkg/c.ts", "pkg/d.ts", "e::odd.py"]
    NAMES = ["run", "save", "User", "get", "x", "", "a.b", "::", "run::save"]

    def _random_graph(self, seed):
        rng = random.Random(seed)
        g = CodeGraph(root_dir=".", use_disk_cache=False)
        for _ in range(120):
            path = rng.choice(self.FILES)
            parts = [rng.choice(self.NAMES) for _ in range(rng.randint(1, 3))]
            qual = "::".join(parts) + rng.choice(["", "", ":", "::"])
            key = f"{path}::{qual}"
            _add(g, key, rng.choice(self.NAMES + [parts[-1]]), path)
        for path in self.FILES:
            for other in rng.sample(self.FILES, 2):
                g.add_edge(f"file:{path}", f"file:{other}")
        return g

    def _queries(self, g):
        qs = set(self.NAMES) | {"User.save", "User::save", "pkg/c.ts::run", "save:", ":", "nope"}
        qs.update(list(g.symbols)[:10])
        qs.update(k.split("::", 1)[1] for k in list(g.symbols)[:20])
        return sorted(qs)

    def _assert_same(self, g):
        for q in self._queries(g):
            for tf in (None, "a.py", "pkg/c.ts", "e::odd.py", "missing.py"):
                self.assertEqual(g._match_target_keys(q, target_file=tf), _ref_match_target_keys(g, q, tf), (q, tf))
            for cf in self.FILES + ["missing.py"]:
                self.assertEqual(g._resolve_callee_keys(q, cf), _ref_resolve_callee_keys(g, q, cf), (q, cf))

    def test_matches_full_scan_exactly(self):
        for seed in range(6):
            self._assert_same(self._random_graph(seed))

    def test_register_and_purge_invalidate(self):
        g = self._random_graph(42)
        self._assert_same(g)  # builds the index
        _add(g, "a.py::brand_new", "brand_new", "a.py")
        self.assertEqual(g._match_target_keys("brand_new"), ["a.py::brand_new"])
        # Same key re-registered with a different short name, size unchanged.
        g._register_symbol("a.py", "file:a.py", CodeSymbol("renamed", "function", "a.py", 1, 2), "a.py::brand_new")
        self.assertEqual(g._resolve_callee_keys("renamed", "a.py"), ["a.py::brand_new"])
        self._assert_same(g)
        g._purge_file("pkg/c.ts")
        self.assertFalse(any(k.startswith("pkg/c.ts::") for k in g._match_target_keys("run")))
        self._assert_same(g)

    def test_fork_does_not_disturb_published_index(self):
        g = self._random_graph(7)
        before = g._match_target_keys("run")
        work = g._fork()
        _add(work, "b.py::run", "run", "b.py")
        work._purge_file("a.py")
        self._assert_same(work)
        # The published version and its index are untouched by the fork.
        self.assertEqual(g._match_target_keys("run"), before)
        self._assert_same(g)
        g._adopt(work)
        self.assertIs(g.symbols, work.symbols)
        self._assert_same(g)

    def test_direct_dict_mutation_with_size_change_is_detected(self):
        g = self._random_graph(3)
        g._match_target_keys("run")
        g.symbols["b.py::zzz_direct"] = CodeSymbol("zzz_direct", "function", "b.py", 1, 1)
        self.assertEqual(g._match_target_keys("zzz_direct"), ["b.py::zzz_direct"])


class TestSymbolIndexAcrossScans(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_perf_scan_")
        self.data = tempfile.mkdtemp(prefix="ts_perf_data_")
        self._env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self._env.start()
        self._write("util.py", "def helper():\n    return 1\n\ndef other():\n    return 2\n")
        self._write("app.py", "from util import helper\n\ndef main():\n    return helper()\n")

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.data, ignore_errors=True)

    def _write(self, rel, text):
        path = os.path.join(self.root, rel)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        st = os.stat(path)
        os.utime(path, (st.st_atime, st.st_mtime + 5))

    def test_rescan_and_cache_load_keep_index_fresh(self):
        g = CodeGraph(self.root, use_disk_cache=True)
        g.scan()
        self.assertEqual(g._match_target_keys("helper"), ["util.py::helper"])
        self.assertEqual(g._resolve_callee_keys("helper", "app.py"), ["util.py::helper"])

        self._write("util.py", "def helper_v2():\n    return 1\n\ndef other():\n    return 2\n")
        g.scan()
        self.assertEqual(g._match_target_keys("helper"), [])
        self.assertEqual(g._match_target_keys("helper_v2"), ["util.py::helper_v2"])
        self.assertEqual(g._match_target_keys("helper_v2"), _ref_match_target_keys(g, "helper_v2"))

        loaded = CodeGraph(self.root, use_disk_cache=True)
        self.assertEqual(loaded._match_target_keys("helper_v2"), ["util.py::helper_v2"])
        self.assertEqual(loaded._match_target_keys("other"), _ref_match_target_keys(loaded, "other"))


class TestLineLookups(unittest.TestCase):
    SAMPLES = ["", "\n", "\n\n", "abc", "a\nb", "a\n\nb\n", "\nx\ny\n\n", "αβ\nγ\r\nδ\n"]

    def test_bisect_helper_matches_prefix_count(self):
        for text in self.SAMPLES:
            offs = _newline_offsets(text)
            for pos in range(len(text) + 1):
                self.assertEqual(_line_at(offs, pos), text[:pos].count("\n") + 1, (text, pos))

    def test_occurrence_lines_match_recount(self):
        content = "x = 1\nfoo()\n\nfoo()  # foo\nbar\nfoo"
        for target in ("foo", "\nfoo", "o", "x", "zzz", "\n"):
            for limit in (1, 2, 5, 50):
                expected = []
                scan = 0
                while len(expected) < limit:
                    pos = content.find(target, scan)
                    if pos < 0:
                        break
                    expected.append(str(content.count("\n", 0, pos) + 1))
                    scan = pos + 1
                self.assertEqual(_target_occurrence_lines(content, target, limit), expected, (target, limit))

    def test_i18n_parser_lines(self):
        text = "export default {\n  a: 'x',\n\n  b: {\n    c: \"y\",\n  },\n  d: [\n    'z',\n  ],\n};\n"
        entries = i18n_strings.parse(text)
        self.assertEqual([e.line for e in entries], [i18n_strings._line_of(text, e.value_start) for e in entries])
        self.assertEqual([e.line for e in entries], [2, 5, 8])
        parser = i18n_strings._Parser(text)
        for pos in range(len(text) + 1):
            self.assertEqual(parser._line(pos), i18n_strings._line_of(text, pos))

    def test_slicer_definition_end(self):
        lines = ["function f() {\n", "  if (x) {\n", "    y();\n", "  }\n", "}\n", "after();\n"]
        self.assertEqual(ToolSlicer._find_definition_end(lines, 1), 5)
        lines = ["const g = () =>\n", "\n", "  { return 1; }\n", "next\n"]
        self.assertEqual(ToolSlicer._find_definition_end(lines, 1), 3)

    def test_graph_route_lines_resolve_enclosing_symbols(self):
        root = tempfile.mkdtemp(prefix="ts_perf_routes_")
        try:
            with open(os.path.join(root, "server.js"), "w", encoding="utf-8") as fh:
                fh.write(
                    "const app = express();\n"
                    "function mountA() {\n"
                    "  app.get('/a', handler);\n"
                    "}\n"
                    "\n"
                    "function mountB() {\n"
                    "  app.post('/b', handler);\n"
                    "}\n"
                    "function load() {\n"
                    "  return fetch('/api/c');\n"
                    "}\n"
                )
            g = CodeGraph(root, use_disk_cache=False)
            g.scan()
            eps = {route: sk for route, sk, _m in g.file_endpoints.get("server.js", [])}
            self.assertEqual(eps.get("/a"), "server.js::mountA")
            self.assertEqual(eps.get("/b"), "server.js::mountB")
            calls = {route: sk for route, sk, _m in g.file_api_calls.get("server.js", [])}
            self.assertEqual(calls.get("/api/c"), "server.js::load")
        finally:
            shutil.rmtree(root, ignore_errors=True)


def _corpus(db_path):
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("SELECT rowid, rel_path, line_no, content FROM code_lines ORDER BY rowid").fetchall()
        spans = dict(
            (r[0], (r[1], r[2])) for r in con.execute("SELECT rel_path, lo, hi FROM code_line_spans").fetchall()
        )
        return rows, spans
    finally:
        con.close()


class TestLineCorpusSpans(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_perf_corpus_")
        self.data = tempfile.mkdtemp(prefix="ts_perf_corpus_db_")
        self.db = os.path.join(self.data, "idx.db")

    def tearDown(self):
        ci._INITIALIZED.discard(os.path.abspath(self.db))
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.data, ignore_errors=True)

    def _write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def _assert_consistent(self):
        rows, spans = _corpus(self.db)
        by_path = {}
        for rowid, rel, _ln, _c in rows:
            by_path.setdefault(rel, []).append(rowid)
        for rel, ids in by_path.items():
            self.assertIn(rel, spans, rel)
            lo, hi = spans[rel]
            self.assertEqual(ids, list(range(lo, hi + 1)), rel)
        for rel, (lo, hi) in spans.items():
            if hi >= lo:
                self.assertIn(rel, by_path)
        return rows, spans

    def _expected_lines(self, rel):
        with open(os.path.join(self.root, rel), encoding="utf-8") as fh:
            return [(rel, i + 1, l) for i, l in enumerate(fh.read().splitlines()) if l.strip()]

    def test_resync_replaces_rows_and_search_matches_plain_inserts(self):
        self._write("a.py", "def alpha():\n    return 'needle'\n")
        self._write("b.py", "needle = 1\n\nprint(needle)\n")
        self._write("empty.py", "\n\n")
        idx = ContextIndex(self.root, db_path=self.db)
        idx.sync_text(["a.py", "b.py", "empty.py"])
        self._write("a.py", "def alpha():\n    x = 'needle'\n    return x\n")
        idx.sync_text(["a.py"])
        idx.sync_text(["empty.py"])
        idx.sync_text([], deleted=["b.py"])
        idx.sync_text(["b.py"])
        rows, spans = self._assert_consistent()
        self.assertEqual(spans["empty.py"], (0, -1))
        got = sorted((r[1], r[2], r[3]) for r in rows)
        self.assertEqual(got, sorted(self._expected_lines("a.py") + self._expected_lines("b.py")))

        # Reference corpus built the old way (implicit rowids, same order).
        ref_db = os.path.join(self.data, "ref.db")
        ref = sqlite3.connect(ref_db)
        ContextIndex._create_fts(ref)
        ref.executemany(
            "INSERT INTO code_lines (rowid, rel_path, line_no, content) VALUES (?, ?, ?, ?)", rows
        )
        ref.commit()
        ref.close()
        from tokensafe.fts_index import CodeFTSIndex

        produced = CodeFTSIndex(self.root, db_path=self.db)
        reference = CodeFTSIndex(self.root, db_path=ref_db)
        try:
            for q in ("needle", "alpha", "return x", "zz", "needle print"):
                self.assertEqual(produced.search(q), reference.search(q), q)
        finally:
            ci._INITIALIZED.discard(os.path.abspath(ref_db))

    def test_v1_index_migrates_spans_and_drops_fragmented_files(self):
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE graph_meta (key TEXT PRIMARY KEY, val TEXT)")
        con.execute("INSERT INTO graph_meta VALUES ('index_schema', '1')")
        con.execute("CREATE TABLE symbols (sym_key TEXT PRIMARY KEY, rel_path TEXT, name TEXT, kind TEXT, line_start INTEGER, line_end INTEGER, signature TEXT)")
        con.execute("CREATE TABLE file_meta (rel_path TEXT PRIMARY KEY, mtime REAL, size INTEGER)")
        ContextIndex._create_fts(con)
        ins = "INSERT INTO code_lines (rel_path, line_no, content) VALUES (?, ?, ?)"
        con.executemany(ins, [("a.py", 1, "aaa one"), ("a.py", 2, "aaa two")])
        con.executemany(ins, [("frag.py", 1, "fff one"), ("b.py", 1, "bbb one"), ("frag.py", 2, "fff two")])
        con.executemany("INSERT INTO file_meta VALUES (?, 1.0, 1)", [("a.py",), ("b.py",), ("frag.py",), ("blank.py",)])
        con.commit()
        con.close()

        ContextIndex(self.root, db_path=self.db)
        rows, spans = self._assert_consistent()
        self.assertEqual(spans["a.py"], (1, 2))
        self.assertEqual(spans["b.py"], (4, 4))
        self.assertEqual(spans["blank.py"], (0, -1))
        self.assertNotIn("frag.py", spans)
        self.assertNotIn("frag.py", {r[1] for r in rows})
        con = sqlite3.connect(self.db)
        try:
            self.assertIsNone(con.execute("SELECT 1 FROM file_meta WHERE rel_path='frag.py'").fetchone())
            names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        finally:
            con.close()
        for name in ("idx_symbols_rel_path", "idx_endpoints_rel_path", "idx_api_calls_rel_path", "idx_file_mounts_rel_path"):
            self.assertIn(name, names)

        self._write("a.py", "fresh line\n")
        idx = ContextIndex(self.root, db_path=self.db)
        idx.sync_text(["a.py"])
        rows, _ = self._assert_consistent()
        self.assertEqual([r[3] for r in rows if r[1] == "a.py"], ["fresh line"])

    def test_rows_from_a_writer_without_spans_are_still_removed(self):
        idx = ContextIndex(self.root, db_path=self.db)
        self._write("a.py", "one\ntwo\n")
        self._write("b.py", "bee\n")
        idx.sync_text(["a.py", "b.py"])
        con = sqlite3.connect(self.db)
        # An older writer re-indexes a.py: full delete, implicit rowids, no span update.
        con.execute("DELETE FROM code_lines WHERE rel_path = 'a.py'")
        con.execute("INSERT INTO code_lines (rel_path, line_no, content) VALUES ('a.py', 1, 'old writer')")
        # ...and indexes c.py with no span at all.
        con.execute("INSERT INTO code_lines (rel_path, line_no, content) VALUES ('c.py', 1, 'old c')")
        con.execute("INSERT OR REPLACE INTO file_meta VALUES ('c.py', 1.0, 1)")
        con.commit()
        con.close()
        self._write("a.py", "new\n")
        self._write("c.py", "new c\n")
        idx.sync_text(["a.py", "c.py"])
        rows, _ = self._assert_consistent()
        self.assertEqual(sorted((r[1], r[3]) for r in rows), [("a.py", "new"), ("b.py", "bee"), ("c.py", "new c")])

    def test_stale_span_never_deletes_another_files_rows(self):
        idx = ContextIndex(self.root, db_path=self.db)
        self._write("a.py", "one\ntwo\n")
        idx.sync_text(["a.py"])
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM code_lines")  # span for a.py is now stale
        con.executemany(
            "INSERT INTO code_lines (rowid, rel_path, line_no, content) VALUES (?, 'z.py', ?, 'zed')",
            [(1, 1), (2, 2)],
        )
        con.commit()
        con.close()
        idx.sync_text([], deleted=["a.py"])
        rows, _ = _corpus(self.db)
        self.assertEqual([(r[0], r[1]) for r in rows], [(1, "z.py"), (2, "z.py")])

    def test_fts_index_files_incremental_and_prune(self):
        self._write("src/a.py", "def a():\n    return 'needle'\n")
        self._write("src/b.py", "needle = 2\n")
        fts = CodeFTSIndex(self.root, db_path=self.db)
        fts.index_files()
        path_a = os.path.join(self.root, "src", "a.py")
        self._write("src/a.py", "def a():\n    return 'needle2'\n\nx = 'needle'\n")
        st = os.stat(path_a)
        os.utime(path_a, (st.st_atime, st.st_mtime + 5))
        stats = fts.index_files()
        self.assertEqual(stats["updated_files"], 1)
        os.remove(os.path.join(self.root, "src", "b.py"))
        stats = fts.index_files()
        self.assertEqual(stats["pruned_files"], 1)
        rows, spans = self._assert_consistent()
        rel_a = os.path.join("src", "a.py")
        self.assertEqual(sorted((r[1], r[2], r[3]) for r in rows), self._expected_lines(rel_a))
        self.assertEqual(set(spans), {rel_a})
        hits = fts.search("needle")
        self.assertEqual(sorted(h["line"] for h in hits), [2, 4])
        fts.clear()
        self.assertEqual(_corpus(self.db), ([], {}))


class TestIncrementalEdges(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_perf_edges_")
        self.data = tempfile.mkdtemp(prefix="ts_perf_edges_db_")
        self._env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self._env.start()
        self._write("core.py", "def core_fn():\n    return 42\n")
        self._write("app.py", "import core\n\ndef main():\n    return core.core_fn()\n")
        self._write("lib.py", "def lib_fn():\n    return 1\n")

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.data, ignore_errors=True)

    def _write(self, rel, text, bump=0):
        path = os.path.join(self.root, rel)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        if bump:
            st = os.stat(path)
            os.utime(path, (st.st_atime, st.st_mtime + bump))

    def _db_edges(self, graph):
        con = sqlite3.connect(graph._cache_path())
        try:
            return {(s, t) for s, t in con.execute("SELECT source, target FROM edges").fetchall()}
        finally:
            con.close()

    @staticmethod
    def _mem_edges(graph):
        return {(s, t) for s, ts in graph.edges.items() for t in ts}

    def test_changed_edge_sources(self):
        old = {"a": {"x"}, "b": {"y"}, "c": set(), "d": {"z"}}
        new = {"a": {"x"}, "b": {"y", "w"}, "e": {"q"}, "f": set()}
        self.assertEqual(_changed_edge_sources(old, new), {"b", "d", "e"})

    def test_db_edges_track_memory_with_partial_writes(self):
        g = CodeGraph(self.root, use_disk_cache=True)
        g.scan()
        self.assertEqual(self._db_edges(g), self._mem_edges(g))

        g2 = CodeGraph(self.root, use_disk_cache=True)  # loaded from SQLite
        self.assertEqual(g2._dirty_edge_sources, set())
        self._write("app.py", "import lib\n\ndef main():\n    return lib.lib_fn()\n", bump=5)
        with mock.patch.object(ContextIndex, "save_graph", autospec=True, side_effect=ContextIndex.save_graph) as spy:
            g2.scan()
        edge_sources = spy.call_args.kwargs["edge_sources"]
        self.assertIsNotNone(edge_sources)
        self.assertIn("file:app.py", edge_sources)
        self.assertNotIn("file:core.py", edge_sources)
        self.assertEqual(self._db_edges(g2), self._mem_edges(g2))
        self.assertIn(("file:app.py", "file:lib.py"), self._db_edges(g2))
        self.assertNotIn(("file:app.py", "file:core.py"), self._db_edges(g2))

        os.remove(os.path.join(self.root, "lib.py"))
        g2.scan()
        self.assertEqual(self._db_edges(g2), self._mem_edges(g2))
        self.assertFalse(any(s.startswith("lib.py::") or s == "file:lib.py" for s, _ in self._db_edges(g2)))

    def test_fresh_graph_and_failed_save_rewrite_all_edges(self):
        g = CodeGraph(self.root, use_disk_cache=True)
        self.assertIsNone(g._dirty_edge_sources)
        with mock.patch.object(ContextIndex, "save_graph", side_effect=sqlite3.OperationalError("boom")):
            g.scan()
        self.assertIsNone(g._dirty_edge_sources)
        self._write("core.py", "def core_fn():\n    return 43\n", bump=5)
        with mock.patch.object(ContextIndex, "save_graph", autospec=True, side_effect=ContextIndex.save_graph) as spy:
            g.scan()
        self.assertIsNone(spy.call_args.kwargs["edge_sources"])
        self.assertEqual(self._db_edges(g), self._mem_edges(g))


if __name__ == "__main__":
    unittest.main()
