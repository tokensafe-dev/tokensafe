"""Unified context index: one file for graph rows and the line corpus.

Pins the properties the kernel promises: the graph scan populates the text
corpus, incremental persistence equals a full rebuild, a pre-kernel cache is
migrated once and removed, and retention actually bounds the directory.
"""

import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe.context_index import (
    ContextIndex,
    index_db_path,
    legacy_fts_db_path,
    legacy_graph_db_path,
)
from tokensafe.fts_index import CodeFTSIndex
from tokensafe.graph_engine import CodeGraph, GraphEngine
from tokensafe.scoped_search import ScopedSearch


class ContextIndexTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_ctx_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_ctx_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self._drop_instances)
        self._write("core.py", "def core_fn():\n    return 42\n")
        self._write("app.py", "import core\n\ndef main():\n    return core.core_fn()\n")

    def _drop_instances(self):
        with GraphEngine._instances_lock:
            GraphEngine._instances.pop(os.path.abspath(self.ws), None)

    def _write(self, name, body):
        path = os.path.join(self.ws, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        return path

    def test_one_file_holds_the_graph_and_the_text_corpus(self):
        graph = CodeGraph(self.ws, use_disk_cache=True)
        self.assertEqual(graph.scan(), 2)

        index = ContextIndex(self.ws)
        self.assertEqual(index.db_path, graph._cache_path())
        con = sqlite3.connect(graph._cache_path())
        try:
            tables = {
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            files = con.execute("SELECT COUNT(*) FROM file_stats").fetchone()[0]
            symbols = con.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
            text_files = con.execute("SELECT COUNT(*) FROM file_meta").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(files, 2)
        self.assertGreaterEqual(symbols, 2)
        self.assertEqual(text_files, 2)

        hits = CodeFTSIndex(self.ws).search("core_fn")
        self.assertTrue(hits, "the graph scan must populate the line corpus")
        self.assertEqual(hits[0]["file"], "core.py")
        self.assertIn("code_lines", tables)
        self.assertIn("file_meta", tables)
        self.assertIn("symbols", tables)

    def test_incremental_persistence_equals_a_full_rebuild(self):
        graph = CodeGraph(self.ws, use_disk_cache=True)
        graph.scan()
        self._write("extra.py", "def extra_fn():\n    return 'extra'\n")
        self.assertEqual(graph.scan(), 1)

        index = ContextIndex(self.ws)
        incremental = {
            row[0]
            for row in sqlite3.connect(index.db_path)
            .execute("SELECT sym_key FROM symbols")
            .fetchall()
        }
        self.assertIn("extra.py::extra_fn", incremental)

        # Wipe the index and force a full rebuild from source.
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(index.db_path + suffix)
            except OSError:
                pass
        with GraphEngine._instances_lock:
            GraphEngine._instances.pop(os.path.abspath(self.ws), None)
        rebuilt = CodeGraph(self.ws, use_disk_cache=True)
        rebuilt.scan(force=True)
        full = {
            row[0]
            for row in sqlite3.connect(ContextIndex(self.ws).db_path)
            .execute("SELECT sym_key FROM symbols")
            .fetchall()
        }
        self.assertEqual(incremental, full)
        self.assertIn("app.py::main", full)

    def test_editing_a_file_replaces_its_lines_and_invalidates_the_age(self):
        graph = CodeGraph(self.ws, use_disk_cache=True)
        graph.scan()
        index = ContextIndex(self.ws)
        fts = CodeFTSIndex(self.ws)
        self.assertTrue(fts.search("core_fn"))
        first_scan = self._last_scanned(index.db_path)
        time.sleep(0.01)

        self._write("core.py", "def renamed_fn():\n    return 7\n")
        graph.scan()

        self.assertFalse(fts.search("def core_fn"), "stale lines must be deleted")
        self.assertTrue(fts.search("renamed_fn"))
        self.assertGreater(self._last_scanned(index.db_path), first_scan)

    @staticmethod
    def _last_scanned(db_path):
        con = sqlite3.connect(db_path)
        try:
            row = con.execute(
                "SELECT val FROM graph_meta WHERE key = 'last_scanned'"
            ).fetchone()
        finally:
            con.close()
        return float(row[0]) if row else 0.0

    def test_a_legacy_graph_and_fts_cache_is_imported_once(self):
        graph = CodeGraph(self.ws, use_disk_cache=False)
        graph.scan()

        legacy_graph = legacy_graph_db_path(self.ws)
        os.makedirs(os.path.dirname(legacy_graph), exist_ok=True)
        con = sqlite3.connect(legacy_graph)
        try:
            con.execute("CREATE TABLE graph_meta (key TEXT PRIMARY KEY, val TEXT)")
            con.execute("CREATE TABLE file_stats (rel_path TEXT PRIMARY KEY, mtime REAL, size INTEGER)")
            con.execute("CREATE TABLE symbols (sym_key TEXT PRIMARY KEY, rel_path TEXT, name TEXT, kind TEXT, line_start INTEGER, line_end INTEGER, signature TEXT)")
            con.execute("CREATE TABLE file_symbols (rel_path TEXT, sym_key TEXT, idx INTEGER, PRIMARY KEY (rel_path, sym_key))")
            con.execute("CREATE TABLE edges (source TEXT, target TEXT, PRIMARY KEY (source, target))")
            con.executemany(
                "INSERT INTO graph_meta VALUES (?, ?)",
                [
                    ("version", "8"),
                    ("root_dir", os.path.abspath(self.ws)),
                    ("backend", graph.backend),
                    ("last_scanned", str(time.time())),
                ],
            )
            con.execute("INSERT INTO file_stats VALUES ('core.py', 1.0, 10)")
            con.execute(
                "INSERT INTO symbols VALUES ('core.py::core_fn', 'core.py', 'core_fn', 'function', 1, 2, 'def core_fn()')"
            )
            con.execute("INSERT INTO file_symbols VALUES ('core.py', 'core.py::core_fn', 0)")
            con.commit()
        finally:
            con.close()

        legacy_fts = legacy_fts_db_path(self.ws)
        os.makedirs(os.path.dirname(legacy_fts), exist_ok=True)
        con = sqlite3.connect(legacy_fts)
        try:
            con.execute("CREATE TABLE file_meta (rel_path TEXT PRIMARY KEY, mtime REAL, size INTEGER)")
            try:
                con.execute(
                    "CREATE VIRTUAL TABLE code_lines USING fts5("
                    "rel_path, line_no UNINDEXED, content, tokenize = 'trigram')"
                )
            except sqlite3.OperationalError:
                con.execute(
                    "CREATE VIRTUAL TABLE code_lines USING fts5("
                    "rel_path, line_no UNINDEXED, content, tokenize = 'unicode61')"
                )
            con.execute("INSERT INTO file_meta VALUES ('core.py', 1.0, 10)")
            con.execute("INSERT INTO code_lines (rel_path, line_no, content) VALUES ('core.py', 1, 'def core_fn():')")
            con.commit()
        finally:
            con.close()

        index = ContextIndex(self.ws)
        con = sqlite3.connect(index.db_path)
        try:
            files = con.execute("SELECT COUNT(*) FROM file_stats").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(files, 1)
        self.assertIn("core.py::core_fn", {row["sym_key"] for row in index.find_symbols("core_fn")})
        self.assertTrue(CodeFTSIndex(self.ws).search("core_fn"))
        self.assertFalse(os.path.exists(legacy_graph))
        self.assertFalse(os.path.exists(legacy_fts))

    def test_prune_removes_old_indexes_and_keeps_the_current_one(self):
        index = ContextIndex(self.ws)
        old = os.path.join(os.path.dirname(index.db_path), "idx_old.db")
        with open(old, "wb") as handle:
            handle.write(b"x" * 128)
        stamp = time.time() - 40 * 86400
        os.utime(old, (stamp, stamp))
        fresh = os.path.join(os.path.dirname(index.db_path), "idx_fresh.db")
        with open(fresh, "wb") as handle:
            handle.write(b"x" * 128)

        stats = ContextIndex.prune(keep_path=index.db_path, max_age_days=30)
        self.assertGreaterEqual(stats["removed"], 1)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))
        self.assertTrue(os.path.exists(index.db_path))

    def test_vendor_directory_is_not_indexed(self):
        os.makedirs(os.path.join(self.ws, "vendor", "dep"), exist_ok=True)
        self._write("vendor/dep/lib.go", "func vendored_dep() {}\n")
        graph = CodeGraph(self.ws, use_disk_cache=True)
        graph.scan()

        index = ContextIndex(self.ws)
        con = sqlite3.connect(index.db_path)
        try:
            text_files = {row[0] for row in con.execute("SELECT rel_path FROM file_meta")}
            graph_files = {row[0] for row in con.execute("SELECT rel_path FROM file_stats")}
        finally:
            con.close()
        self.assertNotIn("vendor/dep/lib.go", text_files)
        self.assertNotIn("vendor/dep/lib.go", graph_files)
        self.assertFalse(CodeFTSIndex(self.ws).search("vendored_dep"))

    def test_maintenance_drops_newly_ignored_rows_and_vacuums_once(self):
        index = ContextIndex(self.ws)
        os.makedirs(os.path.join(self.ws, "vendor", "dep"), exist_ok=True)
        self._write("vendor/dep/lib.go", "func vendored_dep() {}\n" * 40)
        index.sync_text(["vendor/dep/lib.go"])
        con = sqlite3.connect(index.db_path)
        try:
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM file_meta WHERE rel_path = ?", ("vendor/dep/lib.go",)).fetchone()[0],
                1,
            )
        finally:
            con.close()

        self.assertTrue(ContextIndex.maintenance_needed())
        res = ContextIndex.maintain_all()
        self.assertEqual(res["maintained"], 1)
        self.assertEqual(res["purged"], 1)
        self.assertEqual(res["failed"], 0)
        self.assertFalse(ContextIndex.maintenance_needed())

        con = sqlite3.connect(index.db_path)
        try:
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM file_meta WHERE rel_path = ?", ("vendor/dep/lib.go",)).fetchone()[0], 0)
            row = con.execute(
                "SELECT val FROM graph_meta WHERE key = 'maintenance_version'"
            ).fetchone()
            self.assertIsNotNone(row)
        finally:
            con.close()
        # An already-maintained database is skipped on the next pass.
        self.assertEqual(ContextIndex.maintain_all()["maintained"], 0)

    def test_identifier_search_reports_the_index_age(self):
        GraphEngine.get_instance(self.ws)
        result = ScopedSearch.search("core_fn", project_path=self.ws)
        self.assertEqual(result["source"], "graph_symbol_index")
        self.assertIn("index_age_s", result)
        self.assertFalse(result["stale"])
        self.assertEqual(result["coverage"]["source"], "graph_symbol_index")


if __name__ == "__main__":
    unittest.main()
