"""Unified per-workspace context index.

One SQLite database now backs every lookup the engine performs against a
workspace: the AST graph (``symbols``/``edges``/``api_endpoints``), the
line-level FTS corpus (``code_lines``) and the text freshness metadata
(``file_meta``).  ``GraphEngine`` and ``CodeFTSIndex`` are producers/readers of
this one file, so ``scoped_search``, ``smart_read_file``, ``repo_map`` and
``oumv index`` all answer from the same generation of the repository instead
of four unrelated caches that drift at different speeds.

Layout: ``~/.tokensafe/data/index/idx_<sha256(realpath(root))[:16]>.db``
(WAL, one writer at a time, no writes into the project tree).

The previous on-disk caches (``data/graph_cache/<md5>.db`` and
``data/cache/fts/fts_<sha256>.db``) are imported once by ``migrate_legacy``
and then removed; a failed migration simply degrades to a rebuild.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from tokensafe.paths import resolve_data_dir
from tokensafe.repo_layout import DEFAULT_IGNORED_DIRS, split_lines

#: Bumped only when the physical layout below changes incompatibly.
#: v2: ``code_line_spans`` maps each file to the rowid range of its
#: ``code_lines`` rows, plus ``rel_path`` indexes on the per-file tables.
#: v3: ``file_stats`` gains ``content_hash`` + ``scip_doc_hash``; ``edges``
#: gains ``provenance`` ('heuristic' | 'scip').
INDEX_SCHEMA_VERSION = 3

#: Bumped when existing index databases need a one-time compaction pass.
#: Each workspace index records the version it was maintained for; a newer
#: engine value makes ``ContextIndex.maintain_all()`` drop rows for newly
#: ignored directories and VACUUM the file once in a detached background
#: process (DELETE alone never shrinks the SQLite file).
INDEX_MAINTENANCE_VERSION = 1
_MAINTENANCE_MARKER = ".maintenance"

_GRAPH_TABLES = (
    "graph_meta",
    "file_stats",
    "symbols",
    "file_symbols",
    "file_imports",
    "glob_imports",
    "edges",
    "api_endpoints",
    "api_calls",
    "file_mounts",
    "api_links",
)

# Constant SQL kept out of f-strings: the table list above is the only source.
_DELETE_ALL_SQL = {
    "file_stats": "DELETE FROM file_stats",
    "symbols": "DELETE FROM symbols",
    "file_symbols": "DELETE FROM file_symbols",
    "file_imports": "DELETE FROM file_imports",
    "glob_imports": "DELETE FROM glob_imports",
    "edges": "DELETE FROM edges",
    "api_endpoints": "DELETE FROM api_endpoints",
    "api_calls": "DELETE FROM api_calls",
    "file_mounts": "DELETE FROM file_mounts",
    "api_links": "DELETE FROM api_links",
}

# Legacy import is plain row copying: ATTACH with a bound filename and
# dynamically named tables both trip injection guards for no benefit.
_LEGACY_TABLES = {
    "file_stats": (
        "SELECT rel_path, mtime, size FROM file_stats",
        "INSERT OR REPLACE INTO file_stats (rel_path, mtime, size) VALUES (?, ?, ?)",
    ),
    "symbols": (
        "SELECT sym_key, rel_path, name, kind, line_start, line_end, signature FROM symbols",
        "INSERT OR REPLACE INTO symbols (sym_key, rel_path, name, kind, line_start, line_end, signature) VALUES (?, ?, ?, ?, ?, ?, ?)",
    ),
    "file_symbols": (
        "SELECT rel_path, sym_key, idx FROM file_symbols",
        "INSERT OR REPLACE INTO file_symbols (rel_path, sym_key, idx) VALUES (?, ?, ?)",
    ),
    "file_imports": (
        "SELECT rel_path, imported FROM file_imports",
        "INSERT OR REPLACE INTO file_imports (rel_path, imported) VALUES (?, ?)",
    ),
    "glob_imports": (
        "SELECT rel_path, pattern FROM glob_imports",
        "INSERT OR REPLACE INTO glob_imports (rel_path, pattern) VALUES (?, ?)",
    ),
    "edges": (
        "SELECT source, target FROM edges",
        "INSERT OR REPLACE INTO edges (source, target) VALUES (?, ?)",
    ),
    "api_endpoints": (
        "SELECT rel_path, route, sym_key, method FROM api_endpoints",
        "INSERT INTO api_endpoints (rel_path, route, sym_key, method) VALUES (?, ?, ?, ?)",
    ),
    "api_calls": (
        "SELECT rel_path, route, sym_key, method FROM api_calls",
        "INSERT INTO api_calls (rel_path, route, sym_key, method) VALUES (?, ?, ?, ?)",
    ),
    "file_mounts": (
        "SELECT rel_path, prefix, ident, module FROM file_mounts",
        "INSERT INTO file_mounts (rel_path, prefix, ident, module) VALUES (?, ?, ?, ?)",
    ),
    "api_links": (
        "SELECT link_json FROM api_links",
        "INSERT INTO api_links (link_json) VALUES (?)",
    ),
}

_LEGACY_TEXT_TABLES = {
    "file_meta": (
        "SELECT rel_path, mtime, size FROM file_meta",
        "INSERT OR REPLACE INTO file_meta (rel_path, mtime, size) VALUES (?, ?, ?)",
    ),
    "code_lines": (
        "SELECT rel_path, line_no, content FROM code_lines",
        "INSERT INTO code_lines (rel_path, line_no, content) VALUES (?, ?, ?)",
    ),
}

_INIT_LOCK = threading.Lock()
_INITIALIZED: Set[str] = set()

_TEXT_LINE_MAX_CHARS = 2000
_TEXT_LINE_SKIP_OVER = 10000


def _root_key(root: str) -> str:
    return hashlib.sha256(os.path.abspath(root).encode("utf-8")).hexdigest()[:16]


def _rel_path_ignored(rel_path: str) -> bool:
    """True when the path lives under a directory the graph walker ignores."""
    parts = [p for p in str(rel_path or "").replace("\\", "/").split("/") if p]
    if len(parts) < 2:
        return False
    return any(p in DEFAULT_IGNORED_DIRS or p.startswith(".") for p in parts[:-1])


def index_db_path(root: str) -> str:
    """Path of the unified index for ``root`` (created lazily)."""
    base = os.path.join(resolve_data_dir(), "index")
    return os.path.join(base, f"idx_{_root_key(root)}.db")


def legacy_graph_db_path(root: str) -> str:
    base = os.path.join(resolve_data_dir(), "graph_cache")
    key = hashlib.md5(os.path.abspath(root).encode("utf-8")).hexdigest()[:12]
    return os.path.join(base, f"{key}.db")


def legacy_fts_db_path(root: str) -> str:
    base = os.path.join(resolve_data_dir(), "cache", "fts")
    return os.path.join(base, f"fts_{_root_key(root)}.db")


# --------------------------------------------------------------------------
# Line corpus rowid spans.
#
# FTS5 columns are not B-tree indexed, so ``DELETE FROM code_lines WHERE
# rel_path = ?`` scans the whole corpus: re-indexing N files cost O(N x corpus).
# Every writer instead gives a file's lines one contiguous, explicitly assigned
# rowid range and records it in ``code_line_spans``; a per-file delete is then a
# rowid range delete (an FTS5 index lookup). The rowids are the ones FTS5 would
# have picked itself (max + 1 upwards), so ranking ties order as before.
# An empty file gets an empty span (hi < lo) so it is never mistaken for rows
# written by an older writer, which still take the full-scan delete.
# --------------------------------------------------------------------------

_SPANS_DDL = (
    "CREATE TABLE IF NOT EXISTS code_line_spans "
    "(rel_path TEXT PRIMARY KEY, lo INTEGER NOT NULL, hi INTEGER NOT NULL)"
)


def _begin_write(cur: sqlite3.Cursor) -> None:
    """Holds the write lock before span lookups and rowid allocation.

    Python only opens a transaction at the first DML statement, so a SELECT run
    first could read a span or the top rowid that another writer changes before
    our DELETE/INSERT. ``BEGIN IMMEDIATE`` closes that window; ``with con``
    commits it as usual.
    """
    if not cur.connection.in_transaction:
        cur.execute("BEGIN IMMEDIATE")


def _ensure_line_spans(con: sqlite3.Connection) -> None:
    """Creates ``code_line_spans``; on an existing corpus derives it once."""
    existed = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='code_line_spans'"
    ).fetchone()
    con.execute(_SPANS_DDL)
    if not existed:
        _rebuild_line_spans(con)


def _rebuild_line_spans(con: sqlite3.Connection) -> None:
    """Recomputes every span from the rows (migration / legacy import).

    A file whose rows are not one contiguous rowid block is dropped from the
    corpus together with its ``file_meta`` row, so the next sync re-indexes it
    under the span scheme instead of leaving rows a range delete would miss.
    """
    has_lines = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='code_lines'"
    ).fetchone()
    if not has_lines:
        return
    con.execute("DELETE FROM code_line_spans")
    groups = con.execute(
        "SELECT rel_path, MIN(rowid), MAX(rowid), COUNT(*) FROM code_lines GROUP BY rel_path"
    ).fetchall()
    spans: List[Tuple[str, int, int]] = []
    broken: List[str] = []
    for rel_path, lo, hi, count in groups:
        # count == width means every rowid in [lo, hi] belongs to this file.
        if int(count) == int(hi) - int(lo) + 1:
            spans.append((rel_path, int(lo), int(hi)))
        else:
            broken.append(rel_path)
    for rel_path in broken:
        con.execute("DELETE FROM code_lines WHERE rel_path = ?", (rel_path,))
        con.execute("DELETE FROM file_meta WHERE rel_path = ?", (rel_path,))
    con.executemany(
        "INSERT OR REPLACE INTO code_line_spans (rel_path, lo, hi) VALUES (?, ?, ?)", spans
    )
    # Indexed files with no non-blank lines own no rows: record empty spans.
    con.execute(
        "INSERT OR IGNORE INTO code_line_spans (rel_path, lo, hi) "
        "SELECT rel_path, 0, -1 FROM file_meta"
    )


def delete_line_rows(cur: sqlite3.Cursor, rel_path: str) -> None:
    """Removes a file's ``code_lines`` rows (call before its ``file_meta`` row)."""
    _begin_write(cur)
    span = cur.execute(
        "SELECT lo, hi FROM code_line_spans WHERE rel_path = ?", (rel_path,)
    ).fetchone()
    if span is None:
        # No span: either never indexed (nothing to delete) or indexed by an
        # older writer that kept no span -- only then pay for the full scan.
        known = cur.execute(
            "SELECT 1 FROM file_meta WHERE rel_path = ?", (rel_path,)
        ).fetchone()
        if known:
            cur.execute("DELETE FROM code_lines WHERE rel_path = ?", (rel_path,))
        return
    cur.execute("DELETE FROM code_line_spans WHERE rel_path = ?", (rel_path,))
    lo, hi = int(span[0]), int(span[1])
    if hi < lo:
        return
    # The rel_path filter keeps a stale span from touching another file's rows.
    cur.execute(
        "DELETE FROM code_lines WHERE rowid BETWEEN ? AND ? AND rel_path = ?",
        (lo, hi, rel_path),
    )
    if cur.rowcount != hi - lo + 1:
        # Rows were rewritten outside the span map (an older writer): fall back.
        cur.execute("DELETE FROM code_lines WHERE rel_path = ?", (rel_path,))


def insert_line_rows(
    cur: sqlite3.Cursor, rel_path: str, rows: List[Tuple[str, int, str]]
) -> None:
    """Inserts ``(rel_path, line_no, content)`` rows as one contiguous span.

    Call after ``delete_line_rows`` for the same file.
    """
    _begin_write(cur)
    if not rows:
        cur.execute(
            "INSERT OR REPLACE INTO code_line_spans (rel_path, lo, hi) VALUES (?, 0, -1)",
            (rel_path,),
        )
        return
    top = cur.execute("SELECT rowid FROM code_lines ORDER BY rowid DESC LIMIT 1").fetchone()
    lo = (int(top[0]) if top else 0) + 1
    cur.executemany(
        "INSERT INTO code_lines (rowid, rel_path, line_no, content) VALUES (?, ?, ?, ?)",
        [(lo + i, row[0], row[1], row[2]) for i, row in enumerate(rows)],
    )
    cur.execute(
        "INSERT OR REPLACE INTO code_line_spans (rel_path, lo, hi) VALUES (?, ?, ?)",
        (rel_path, lo, lo + len(rows) - 1),
    )


#: A checkpointed -wal keeps its high-water size on disk until someone truncates
#: it: one bulk re-index left a 115 MB -wal next to an idle index.
WAL_SIZE_LIMIT_BYTES = 4 * 1024 * 1024
#: Free pages worth a VACUUM: both a real amount and a real share of the file.
_COMPACT_MIN_FREE_BYTES = 16 * 1024 * 1024
_COMPACT_MIN_FREE_SHARE = 0.25


def _index_usage(path: str) -> Tuple[float, int]:
    """(last write, bytes on disk) of one index, its -wal included.

    In WAL mode a busy index can keep an old mtime on the main file while every
    recent write sits in the -wal, so the main file alone looks abandoned.
    """
    st = os.stat(path)
    mtime, size = st.st_mtime, st.st_size
    try:
        wal = os.stat(path + "-wal")
        mtime, size = max(mtime, wal.st_mtime), size + wal.st_size
    except OSError:
        pass
    return mtime, size


def _index_is_orphan(path: str) -> bool:
    """True when the index can never be read again: no root, or a deleted one.

    A root whose parent directory is missing too may just be an unmounted
    volume; that index is left to the ordinary age limit.
    """
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.2)
        try:
            row = con.execute("SELECT val FROM graph_meta WHERE key = 'root_dir'").fetchone()
            if row is None or not row[0]:
                # Text-only indexes record no root; only an empty one is junk.
                return con.execute("SELECT 1 FROM file_meta LIMIT 1").fetchone() is None
        finally:
            con.close()
    except sqlite3.Error:
        return False
    root = str(row[0])
    return not os.path.exists(root) and os.path.isdir(os.path.dirname(root))


def _unlink_idle_db(path: str) -> bool:
    """Deletes an index only when no other connection has it open.

    Leaving WAL mode needs an exclusive lock, so it fails while any process is
    still attached. A file that is not a database has no users to protect.
    """
    try:
        con = sqlite3.connect(path, timeout=0)
        try:
            con.execute("PRAGMA journal_mode = DELETE").fetchone()
        finally:
            con.close()
    except sqlite3.OperationalError:
        return False
    except sqlite3.DatabaseError:
        pass
    _unlink_db(path)
    return not os.path.exists(path)


def _truncate_wal(path: str) -> None:
    """Returns an oversized -wal to the filesystem; skipped while it is busy."""
    try:
        if os.path.getsize(path + "-wal") <= WAL_SIZE_LIMIT_BYTES:
            return
        con = sqlite3.connect(path, timeout=0)
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        pass


def _unlink_db(path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass


class ContextIndex:
    """One index, many readers: graph rows + line corpus in a single file."""

    def __init__(self, root: str, db_path: Optional[str] = None):
        self.root = os.path.abspath(root)
        self.db_path = os.path.abspath(db_path or index_db_path(self.root))
        self._ensure_schema()

    # ------------------------------------------------------------------ setup
    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            con.execute("PRAGMA journal_mode = WAL;")
            con.execute("PRAGMA synchronous = NORMAL;")
            con.execute("PRAGMA busy_timeout = 5000;")
            con.execute(f"PRAGMA journal_size_limit = {WAL_SIZE_LIMIT_BYTES};")
        except sqlite3.Error:
            con.close()
            raise
        return con

    def _schema_ok(self) -> bool:
        """Read-only readiness check: a warm index needs no DDL transaction.

        Every hook is a fresh interpreter, so ``CREATE TABLE IF NOT EXISTS``
        used to run (and take a write lock) on each call; against a 39 MB index
        that contended with the previous process's WAL checkpoint and produced
        multi-second outliers.
        """
        try:
            con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2.0)
        except sqlite3.Error:
            return False
        try:
            row = con.execute(
                "SELECT val FROM graph_meta WHERE key = 'index_schema'"
            ).fetchone()
            tables = con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('symbols', 'file_meta', 'code_lines', 'code_line_spans')"
            ).fetchall()
            if not (bool(row) and len(tables) == 4):
                return False
            fs_cols = {c[1] for c in con.execute("PRAGMA table_info(file_stats)").fetchall()}
            ed_cols = {c[1] for c in con.execute("PRAGMA table_info(edges)").fetchall()}
            return (
                "content_hash" in fs_cols
                and "scip_doc_hash" in fs_cols
                and "provenance" in ed_cols
            )
        except sqlite3.Error:
            return False
        finally:
            con.close()

    def _ensure_schema(self) -> None:
        if self.db_path in _INITIALIZED and os.path.exists(self.db_path):
            return
        with _INIT_LOCK:
            if self.db_path in _INITIALIZED and os.path.exists(self.db_path):
                return
            if os.path.exists(self.db_path) and self._schema_ok():
                _INITIALIZED.add(self.db_path)
                return
            _INITIALIZED.discard(self.db_path)
            first_time = not os.path.exists(self.db_path)
            try:
                self._create_schema()
                if first_time:
                    self._migrate_legacy()
            except sqlite3.DatabaseError:
                # A corrupt index is a cache, never data: rebuild once.
                _unlink_db(self.db_path)
                self._create_schema()
            _INITIALIZED.add(self.db_path)

    def _create_schema(self) -> None:
        con = self._connect()
        try:
            with con:
                con.execute("CREATE TABLE IF NOT EXISTS graph_meta (key TEXT PRIMARY KEY, val TEXT)")
                con.execute(
                    "CREATE TABLE IF NOT EXISTS file_stats "
                    "(rel_path TEXT PRIMARY KEY, mtime REAL, size INTEGER, "
                    "content_hash TEXT NOT NULL DEFAULT '', scip_doc_hash TEXT NOT NULL DEFAULT '')"
                )
                con.execute("CREATE TABLE IF NOT EXISTS symbols (sym_key TEXT PRIMARY KEY, rel_path TEXT, name TEXT, kind TEXT, line_start INTEGER, line_end INTEGER, signature TEXT)")
                con.execute("CREATE TABLE IF NOT EXISTS file_symbols (rel_path TEXT, sym_key TEXT, idx INTEGER, PRIMARY KEY (rel_path, sym_key))")
                con.execute("CREATE TABLE IF NOT EXISTS file_imports (rel_path TEXT, imported TEXT, PRIMARY KEY (rel_path, imported))")
                con.execute("CREATE TABLE IF NOT EXISTS glob_imports (rel_path TEXT, pattern TEXT, PRIMARY KEY (rel_path, pattern))")
                con.execute(
                    "CREATE TABLE IF NOT EXISTS edges "
                    "(source TEXT, target TEXT, provenance TEXT NOT NULL DEFAULT 'heuristic', PRIMARY KEY (source, target))"
                )
                fs_cols = {c[1] for c in con.execute("PRAGMA table_info(file_stats)").fetchall()}
                if "content_hash" not in fs_cols:
                    con.execute("ALTER TABLE file_stats ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")
                if "scip_doc_hash" not in fs_cols:
                    con.execute("ALTER TABLE file_stats ADD COLUMN scip_doc_hash TEXT NOT NULL DEFAULT ''")
                ed_cols = {c[1] for c in con.execute("PRAGMA table_info(edges)").fetchall()}
                if "provenance" not in ed_cols:
                    con.execute("ALTER TABLE edges ADD COLUMN provenance TEXT NOT NULL DEFAULT 'heuristic'")
                con.execute("CREATE TABLE IF NOT EXISTS api_endpoints (rel_path TEXT, route TEXT, sym_key TEXT, method TEXT)")
                con.execute("CREATE TABLE IF NOT EXISTS api_calls (rel_path TEXT, route TEXT, sym_key TEXT, method TEXT)")
                con.execute("CREATE TABLE IF NOT EXISTS file_mounts (rel_path TEXT, prefix TEXT, ident TEXT, module TEXT)")
                con.execute("CREATE TABLE IF NOT EXISTS api_links (link_json TEXT)")
                con.execute("CREATE TABLE IF NOT EXISTS file_meta (rel_path TEXT PRIMARY KEY, mtime REAL, size INTEGER)")
                try:
                    con.execute("CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name)")
                    con.execute("CREATE INDEX IF NOT EXISTS idx_symbols_name_nocase ON symbols(name COLLATE NOCASE)")
                    con.execute("CREATE INDEX IF NOT EXISTS idx_endpoints_route ON api_endpoints(route)")
                    # Per-file deletes on tables whose key does not lead with rel_path.
                    con.execute("CREATE INDEX IF NOT EXISTS idx_symbols_rel_path ON symbols(rel_path)")
                    con.execute("CREATE INDEX IF NOT EXISTS idx_endpoints_rel_path ON api_endpoints(rel_path)")
                    con.execute("CREATE INDEX IF NOT EXISTS idx_api_calls_rel_path ON api_calls(rel_path)")
                    con.execute("CREATE INDEX IF NOT EXISTS idx_file_mounts_rel_path ON file_mounts(rel_path)")
                except sqlite3.Error:
                    pass
                self._create_fts(con)
                _ensure_line_spans(con)
        finally:
            con.close()

    @staticmethod
    def _create_fts(con: sqlite3.Connection) -> None:
        exists = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='code_lines'"
        ).fetchone()
        if exists:
            return
        try:
            con.execute(
                'CREATE VIRTUAL TABLE code_lines USING fts5('
                'rel_path, line_no UNINDEXED, content, tokenize = "trigram")'
            )
        except sqlite3.OperationalError:
            con.execute(
                'CREATE VIRTUAL TABLE code_lines USING fts5('
                'rel_path, line_no UNINDEXED, content, tokenize = "unicode61")'
            )

    def _migrate_legacy(self) -> None:
        """Imports the two pre-kernel caches, then deletes them."""
        old_graph = legacy_graph_db_path(self.root)
        old_fts = legacy_fts_db_path(self.root)
        if not os.path.exists(old_graph) and not os.path.exists(old_fts):
            return
        try:
            if os.path.exists(old_graph) and self._import_graph(old_graph):
                _unlink_db(old_graph)
            if os.path.exists(old_fts) and self._import_fts(old_fts):
                _unlink_db(old_fts)
        except sqlite3.Error:
            # Keep the legacy files: the next scan rebuilds from source.
            return

    def _copy_legacy(self, legacy_path: str, tables: Dict[str, Tuple[str, str]]) -> bool:
        try:
            src = sqlite3.connect(legacy_path, timeout=5.0)
        except sqlite3.Error:
            return False
        try:
            dst = self._connect()
            try:
                with dst:
                    for select_sql, insert_sql in tables.values():
                        try:
                            cursor = src.execute(select_sql)
                        except sqlite3.Error:
                            continue
                        while True:
                            rows = cursor.fetchmany(2000)
                            if not rows:
                                break
                            dst.executemany(insert_sql, rows)
            finally:
                dst.close()
        finally:
            src.close()
        return True

    def _import_graph(self, legacy_path: str) -> bool:
        try:
            src = sqlite3.connect(legacy_path, timeout=5.0)
            try:
                meta = dict(src.execute("SELECT key, val FROM graph_meta").fetchall())
            finally:
                src.close()
        except sqlite3.Error:
            return False
        if meta.get("root_dir") != self.root:
            return False
        if not self._copy_legacy(legacy_path, _LEGACY_TABLES):
            return False
        con = self._connect()
        try:
            with con:
                con.executemany(
                    "INSERT OR REPLACE INTO graph_meta (key, val) VALUES (?, ?)",
                    [
                        ("root_dir", self.root),
                        ("backend", meta.get("backend", "")),
                        ("last_scanned", meta.get("last_scanned", "0")),
                        ("version", meta.get("version", "0")),
                    ],
                )
        finally:
            con.close()
        return True

    def _import_fts(self, legacy_path: str) -> bool:
        if not self._copy_legacy(legacy_path, _LEGACY_TEXT_TABLES):
            return False
        # Copied rows carry no spans yet.
        con = self._connect()
        try:
            with con:
                _rebuild_line_spans(con)
        finally:
            con.close()
        return True

    # -------------------------------------------------------- graph persistence
    @staticmethod
    def _delete_file_rows(cur: sqlite3.Cursor, rel_path: str) -> None:
        cur.execute("DELETE FROM symbols WHERE rel_path = ?", (rel_path,))
        cur.execute("DELETE FROM file_symbols WHERE rel_path = ?", (rel_path,))
        cur.execute("DELETE FROM file_imports WHERE rel_path = ?", (rel_path,))
        cur.execute("DELETE FROM glob_imports WHERE rel_path = ?", (rel_path,))
        cur.execute("DELETE FROM api_endpoints WHERE rel_path = ?", (rel_path,))
        cur.execute("DELETE FROM api_calls WHERE rel_path = ?", (rel_path,))
        cur.execute("DELETE FROM file_mounts WHERE rel_path = ?", (rel_path,))
        cur.execute("DELETE FROM file_stats WHERE rel_path = ?", (rel_path,))

    @staticmethod
    def _insert_file_rows(cur: sqlite3.Cursor, graph: Any, rel_path: str) -> None:
        stat = graph.file_stats.get(rel_path)
        if stat is None:
            return
        content_hash = str((getattr(graph, "file_hashes", None) or {}).get(rel_path, "") or "")
        scip_hash = str((getattr(graph, "scip_doc_hashes", None) or {}).get(rel_path, "") or "")
        cur.execute(
            "INSERT OR REPLACE INTO file_stats (rel_path, mtime, size, content_hash, scip_doc_hash) "
            "VALUES (?, ?, ?, ?, ?)",
            (rel_path, float(stat[0]), int(stat[1]), content_hash, scip_hash),
        )
        sym_keys = graph.file_symbols.get(rel_path, [])
        for idx, sym_key in enumerate(sym_keys):
            cur.execute(
                "INSERT OR REPLACE INTO file_symbols (rel_path, sym_key, idx) VALUES (?, ?, ?)",
                (rel_path, sym_key, idx),
            )
            sym = graph.symbols.get(sym_key)
            if sym is None:
                continue
            cur.execute(
                "INSERT OR REPLACE INTO symbols (sym_key, rel_path, name, kind, line_start, line_end, signature) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sym_key, rel_path, sym.name, sym.kind, sym.line_start, sym.line_end, sym.signature),
            )
        for imported in graph.file_imports.get(rel_path, ()):
            cur.execute(
                "INSERT OR IGNORE INTO file_imports (rel_path, imported) VALUES (?, ?)",
                (rel_path, imported),
            )
        for pattern in graph.glob_imports.get(rel_path, ()):
            cur.execute(
                "INSERT OR IGNORE INTO glob_imports (rel_path, pattern) VALUES (?, ?)",
                (rel_path, pattern),
            )
        for ep in graph.file_endpoints.get(rel_path, ()):
            cur.execute(
                "INSERT INTO api_endpoints (rel_path, route, sym_key, method) VALUES (?, ?, ?, ?)",
                (rel_path, ep[0], ep[1], ep[2] if len(ep) > 2 else None),
            )
        for call in graph.file_api_calls.get(rel_path, ()):
            cur.execute(
                "INSERT INTO api_calls (rel_path, route, sym_key, method) VALUES (?, ?, ?, ?)",
                (rel_path, call[0], call[1], call[2] if len(call) > 2 else None),
            )
        for mount in graph.file_mounts.get(rel_path, ()):
            cur.execute(
                "INSERT INTO file_mounts (rel_path, prefix, ident, module) VALUES (?, ?, ?, ?)",
                (rel_path, mount[0], mount[1], mount[2] if len(mount) > 2 else ""),
            )

    def save_graph(
        self,
        graph: Any,
        changed: Optional[Iterable[str]] = None,
        deleted: Optional[Iterable[str]] = None,
        edge_sources: Optional[Iterable[str]] = None,
    ) -> None:
        """Persists graph rows. ``changed=None`` means a full rewrite.

        Per-file tables are written incrementally for ``changed``/``deleted``.
        ``edges`` is keyed by source node: with ``edge_sources`` (every source
        whose outgoing set changed since the last save, whatever file it lives
        in -- import resolution and API linking touch unchanged files too) only
        those sources' rows are replaced; without it, or on a full rewrite, the
        table is rewritten. ``api_links`` is always replaced wholesale.
        """
        changed_set: Optional[Set[str]] = None if changed is None else set(changed)
        deleted_set: Set[str] = set(deleted or ())
        edge_set: Optional[Set[str]] = (
            None if (changed_set is None or edge_sources is None) else set(edge_sources)
        )
        con = self._connect()
        try:
            with con:
                cur = con.cursor()
                if changed_set is None:
                    for table in _DELETE_ALL_SQL:
                        cur.execute(_DELETE_ALL_SQL[table])
                    for rel_path in list(graph.file_stats.keys()):
                        self._insert_file_rows(cur, graph, rel_path)
                else:
                    for rel_path in changed_set | deleted_set:
                        self._delete_file_rows(cur, rel_path)
                    for rel_path in changed_set - deleted_set:
                        self._insert_file_rows(cur, graph, rel_path)
                prov_map = getattr(graph, "edge_provenance", None) or {}
                if edge_set is None:
                    cur.execute("DELETE FROM edges")
                    cur.executemany(
                        "INSERT OR IGNORE INTO edges (source, target, provenance) VALUES (?, ?, ?)",
                        [
                            (src, tgt, prov_map.get((src, tgt), "heuristic"))
                            for src, tgts in graph.edges.items()
                            for tgt in tgts
                        ],
                    )
                elif edge_set:
                    cur.executemany(
                        "DELETE FROM edges WHERE source = ?", [(src,) for src in edge_set]
                    )
                    cur.executemany(
                        "INSERT OR IGNORE INTO edges (source, target, provenance) VALUES (?, ?, ?)",
                        [
                            (src, tgt, prov_map.get((src, tgt), "heuristic"))
                            for src in edge_set
                            for tgt in graph.edges.get(src, ())
                        ],
                    )
                cur.execute("DELETE FROM api_links")
                cur.executemany(
                    "INSERT INTO api_links (link_json) VALUES (?)",
                    [(json.dumps(lk, ensure_ascii=False),) for lk in graph.api_links],
                )
                cur.executemany(
                    "INSERT OR REPLACE INTO graph_meta (key, val) VALUES (?, ?)",
                    [
                        ("version", _graph_schema_version()),
                        ("root_dir", self.root),
                        ("backend", getattr(graph, "backend", "")),
                        ("last_scanned", str(getattr(graph, "last_scanned", 0.0))),
                        ("index_schema", str(INDEX_SCHEMA_VERSION)),
                    ],
                )
        finally:
            con.close()

    # ------------------------------------------------------------ text corpus
    def sync_text(
        self,
        changed: Iterable[str],
        deleted: Iterable[str] = (),
        max_file_size_bytes: int = 512 * 1024,
    ) -> int:
        """Re-indexes lines only for files the graph scan just touched."""
        changed_set = set(changed)
        deleted_set = set(deleted)
        if not changed_set and not deleted_set:
            return 0
        indexed = 0
        con = self._connect()
        try:
            with con:
                cur = con.cursor()
                for rel_path in deleted_set - changed_set:
                    self._delete_text_rows(cur, rel_path)
                for rel_path in changed_set:
                    full_path = os.path.join(self.root, rel_path)
                    try:
                        st = os.stat(full_path)
                    except OSError:
                        self._delete_text_rows(cur, rel_path)
                        continue
                    if st.st_size > max_file_size_bytes:
                        self._delete_text_rows(cur, rel_path)
                        continue
                    try:
                        with open(full_path, "r", encoding="utf-8", errors="replace") as fh:
                            lines = split_lines(fh.read())
                    except OSError:
                        continue
                    self._delete_text_rows(cur, rel_path)
                    batch = [
                        (rel_path, idx + 1, line[:_TEXT_LINE_MAX_CHARS])
                        for idx, line in enumerate(lines)
                        if line.strip() and len(line) <= _TEXT_LINE_SKIP_OVER
                    ]
                    insert_line_rows(cur, rel_path, batch)
                    indexed += len(batch)
                    cur.execute(
                        "INSERT OR REPLACE INTO file_meta (rel_path, mtime, size) VALUES (?, ?, ?)",
                        (rel_path, st.st_mtime, st.st_size),
                    )
        finally:
            con.close()
        return indexed

    @staticmethod
    def _delete_text_rows(cur: sqlite3.Cursor, rel_path: str) -> None:
        delete_line_rows(cur, rel_path)
        cur.execute("DELETE FROM file_meta WHERE rel_path = ?", (rel_path,))

    # ------------------------------------------------------------- reads
    def find_symbols(self, name: str, limit: int = 20, kind: Optional[str] = None, mode: str = "auto") -> List[Dict[str, Any]]:
        """Exact, then case-insensitive, then prefix/suffix/contains lookups.

        mode="identifier" keeps the declaration-lookup contract (exact name, plus
        a suffix match only for CamelCase/underscore queries); mode="auto"
        also accepts prefix and contains matches, ranked after the exact ones.
        """
        query = str(name or "").strip()
        if not query:
            return []
        norm_mode = str(mode or "auto").lower().strip()
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        nocase = query.lower()
        prefix = escaped + "%"
        suffix = "%" + escaped
        contains = "%" + escaped + "%"
        suffix_ok = norm_mode != "identifier" or any(ch.isupper() for ch in query) or "_" in query

        rank_cases = ["WHEN name = ? THEN 0", "WHEN name = ? COLLATE NOCASE THEN 1"]
        rank_params: List[Any] = [query, nocase]
        where = ["name = ? COLLATE NOCASE"]
        where_params: List[Any] = [nocase]
        if norm_mode == "identifier":
            if suffix_ok:
                rank_cases.append("WHEN name LIKE ? ESCAPE '\\' COLLATE NOCASE THEN 3")
                rank_params.append(suffix)
                where.append("name LIKE ? ESCAPE '\\' COLLATE NOCASE")
                where_params.append(suffix)
        else:
            rank_cases.extend([
                "WHEN name LIKE ? ESCAPE '\\' COLLATE NOCASE THEN 2",
                "WHEN name LIKE ? ESCAPE '\\' COLLATE NOCASE THEN 3",
                "WHEN name LIKE ? ESCAPE '\\' COLLATE NOCASE THEN 4",
            ])
            rank_params.extend([prefix, suffix, contains])
            where.extend([
                "name LIKE ? ESCAPE '\\' COLLATE NOCASE",
                "name LIKE ? ESCAPE '\\' COLLATE NOCASE",
                "name LIKE ? ESCAPE '\\' COLLATE NOCASE",
            ])
            where_params.extend([prefix, suffix, contains])

        sql = (
            "SELECT sym_key, rel_path, name, kind, line_start, line_end, signature, "
            "CASE " + " ".join(rank_cases) + " ELSE 9 END AS match_rank FROM symbols WHERE ("
            + " OR ".join(where) + ")"
        )
        params: List[Any] = list(rank_params) + list(where_params)
        if kind:
            sql += " AND lower(kind) = lower(?)"
            params.append(str(kind).strip())
        sql += " ORDER BY match_rank, length(name), sym_key LIMIT ?"
        params.append(int(limit))
        try:
            con = self._connect()
            try:
                rows = con.execute(sql, tuple(params)).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return []
        return [
            {
                "sym_key": row[0],
                "file": row[1],
                "name": row[2],
                "kind": row[3],
                "line_start": row[4],
                "line_end": row[5],
                "signature": row[6],
            }
            for row in rows
        ]

    def file_stats(self, rel_paths: Iterable[str]) -> Dict[str, Tuple[float, int]]:
        """(mtime, size) each file had when its symbols were indexed."""
        out: Dict[str, Tuple[float, int]] = {}
        try:
            con = self._connect()
            try:
                for rel in rel_paths:
                    row = con.execute(
                        "SELECT mtime, size FROM file_stats WHERE rel_path = ?", (rel,)
                    ).fetchone()
                    if row:
                        out[rel] = (float(row[0]), int(row[1]))
            finally:
                con.close()
        except sqlite3.Error:
            return {}
        return out

    # ---------------------------------------------------------- maintenance
    @staticmethod
    def _maintenance_version(con: sqlite3.Connection) -> int:
        try:
            row = con.execute(
                "SELECT val FROM graph_meta WHERE key = 'maintenance_version'"
            ).fetchone()
        except sqlite3.Error:
            return 0
        try:
            return int(row[0]) if row and row[0] is not None else 0
        except (TypeError, ValueError):
            return 0

    @classmethod
    def maintenance_needed(cls) -> bool:
        """Cheap gate: True when an upgrade left per-workspace indexes to compact."""
        index_dir = os.path.join(resolve_data_dir(), "index")
        marker = os.path.join(index_dir, _MAINTENANCE_MARKER)
        try:
            with open(marker, "r", encoding="utf-8") as fh:
                if fh.read().strip() == str(INDEX_MAINTENANCE_VERSION):
                    return False
        except OSError:
            pass
        try:
            return any(
                name.startswith("idx_") and name.endswith(".db")
                for name in os.listdir(index_dir)
            )
        except OSError:
            return False

    @classmethod
    def _worth_compacting(cls, con: sqlite3.Connection) -> bool:
        """True when deleted rows left enough free pages to pay for a VACUUM."""
        free = int(con.execute("PRAGMA freelist_count").fetchone()[0])
        pages = int(con.execute("PRAGMA page_count").fetchone()[0])
        page_size = int(con.execute("PRAGMA page_size").fetchone()[0])
        return (
            free * page_size >= _COMPACT_MIN_FREE_BYTES
            and free >= pages * _COMPACT_MIN_FREE_SHARE
        )

    @classmethod
    def _maintain_db(cls, db_path: str, compact: bool = False) -> Dict[str, Any]:
        """Drops rows that new ignore rules exclude, then VACUUMs once per version.

        ``DELETE`` never returns pages to the filesystem, so an index whose
        corpus shrank (e.g. vendor files newly ignored) stays large until
        ``VACUUM``. A failure (busy database) leaves the marker unset so the
        pass is retried later; the index is only a cache. ``compact`` also
        VACUUMs an already maintained index that has grown large free space.
        """
        result: Dict[str, Any] = {
            "db": os.path.basename(db_path or ""),
            "status": "skipped",
            "purged": 0,
            "freed_bytes": 0,
        }
        if not db_path or not os.path.exists(db_path):
            return result
        try:
            size_before = os.path.getsize(db_path)
            con = sqlite3.connect(db_path, timeout=10.0)
            try:
                con.execute("PRAGMA busy_timeout = 10000")
                tables = {
                    row[0]
                    for row in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "graph_meta" not in tables:
                    return result
                if cls._maintenance_version(con) >= INDEX_MAINTENANCE_VERSION:
                    if not (compact and cls._worth_compacting(con)):
                        return result
                purged = 0
                if "file_meta" in tables and "code_lines" in tables:
                    drop = [
                        row[0]
                        for row in con.execute("SELECT rel_path FROM file_meta").fetchall()
                        if _rel_path_ignored(row[0])
                    ]
                    if drop:
                        cur = con.cursor()
                        with con:
                            for rel_path in drop:
                                cls._delete_text_rows(cur, rel_path)
                        purged = len(drop)
                else:
                    con.commit()
                # VACUUM needs the connection outside a transaction.
                con.execute("VACUUM")
                with con:
                    con.execute(
                        "INSERT OR REPLACE INTO graph_meta (key, val) VALUES (?, ?)",
                        ("maintenance_version", str(INDEX_MAINTENANCE_VERSION)),
                    )
                try:
                    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                size_after = os.path.getsize(db_path)
                result.update(
                    status="ok",
                    purged=purged,
                    freed_bytes=max(0, size_before - size_after),
                )
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:
            result.update(status="error", error=str(exc))
        return result

    @classmethod
    def maintain_all(cls) -> Dict[str, Any]:
        """Runs the versioned maintenance pass over every per-workspace index."""
        index_dir = os.path.join(resolve_data_dir(), "index")
        try:
            names = sorted(
                name for name in os.listdir(index_dir)
                if name.startswith("idx_") and name.endswith(".db")
            )
        except OSError:
            names = []
        results: List[Dict[str, Any]] = []
        failed = 0
        for name in names:
            res = cls._maintain_db(os.path.join(index_dir, name))
            if res.get("status") == "error":
                failed += 1
            if res.get("status") in ("ok", "error"):
                results.append(res)
        if not failed:
            try:
                os.makedirs(index_dir, exist_ok=True)
                with open(os.path.join(index_dir, _MAINTENANCE_MARKER), "w", encoding="utf-8") as fh:
                    fh.write(str(INDEX_MAINTENANCE_VERSION))
            except OSError:
                pass
        return {
            "version": INDEX_MAINTENANCE_VERSION,
            "maintained": sum(1 for r in results if r.get("status") == "ok"),
            "failed": failed,
            "purged": sum(int(r.get("purged", 0)) for r in results),
            "freed_bytes": sum(int(r.get("freed_bytes", 0)) for r in results),
            "results": results,
        }

    # ------------------------------------------------------------- retention
    @classmethod
    def prune(
        cls,
        keep_path: Optional[str] = None,
        max_age_days: float = 30.0,
        max_mb: Optional[int] = None,
    ) -> Dict[str, int]:
        """Bounds ``data/index`` and removes migrated legacy directories.

        At most hourly: indexes of deleted roots go after a day idle, others by
        age or the size cap, and never while another process has one open.
        """
        data_dir = resolve_data_dir()
        removed = 0
        freed = 0
        try:
            if max_mb is None:
                max_mb = int(os.environ.get("TOKENSAFE_INDEX_MAX_MB", "2048"))
        except ValueError:
            max_mb = 2048
        index_dir = os.path.join(data_dir, "index")
        marker = os.path.join(index_dir, ".pruned")
        try:
            if time.time() - os.path.getmtime(marker) < 3600:
                _prune_legacy_dirs(data_dir, keep_path, max_age_days)
                freed = 0
                if keep_path:
                    freed = max(0, int(cls._maintain_db(keep_path).get("freed_bytes", 0)))
                return {"removed": 0, "freed_bytes": freed}
        except OSError:
            pass
        try:
            keep_abs = os.path.abspath(keep_path) if keep_path else ""
            now = time.time()
            entries: List[Tuple[float, int, str]] = []
            total = 0
            for name in os.listdir(index_dir):
                if not name.endswith(".db"):
                    continue
                path = os.path.join(index_dir, name)
                try:
                    mtime, size = _index_usage(path)
                except OSError:
                    continue
                entries.append((mtime, size, path))
                total += size
            entries.sort(reverse=True)
            for idx, (mtime, size, path) in enumerate(entries):
                if os.path.abspath(path) == keep_abs or (now - mtime) < 3600:
                    continue
                too_old = (now - mtime) > max_age_days * 86400
                over_cap = idx >= 400
                over_bytes = total > max_mb * 1024 * 1024
                if not (too_old or over_cap or over_bytes):
                    if (now - mtime) < 86400 or not _index_is_orphan(path):
                        _truncate_wal(path)
                        continue
                if not _unlink_idle_db(path):
                    continue
                total -= size
                removed += 1
                freed += size
            os.makedirs(index_dir, exist_ok=True)
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write(str(int(now)))
        except OSError:
            pass
        _prune_legacy_dirs(data_dir, keep_path, max_age_days)
        if keep_path:
            freed += max(0, int(cls._maintain_db(keep_path, compact=True).get("freed_bytes", 0)))
        return {"removed": removed, "freed_bytes": freed}


def _graph_schema_version() -> str:
    from tokensafe.repo_layout import CACHE_SCHEMA_VERSION

    return str(CACHE_SCHEMA_VERSION)


def _prune_legacy_dirs(data_dir: str, keep_path: Optional[str], max_age_days: float = 30.0) -> None:
    """Deletes pre-kernel cache files that have not been touched in a month.

    Files are deleted by age, never wholesale: a root whose owner has not run
    a graph tool since the upgrade still has its legacy cache available for
    ``ContextIndex.migrate_legacy`` to import on first use.
    """
    now = time.time()
    for sub, suffix in (("graph_cache", ".db"), (os.path.join("cache", "fts"), ".db")):
        directory = os.path.join(data_dir, sub)
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            if not name.endswith(suffix):
                continue
            path = os.path.join(directory, name)
            if keep_path and os.path.abspath(path) == os.path.abspath(keep_path):
                continue
            try:
                if now - os.path.getmtime(path) < max_age_days * 86400:
                    continue
            except OSError:
                continue
            _unlink_db(path)
