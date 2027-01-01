"""
TokenSafe SQLite FTS5 Code Search Engine (v3.3.0).

High-performance, BM25-ranked full-text search across codebases using SQLite's
native FTS5 module with the trigram tokenizer.
- Zero external dependencies: uses Python's standard `sqlite3` library.
- Sub-millisecond substring & identifier matching (camelCase, snake_case, symbols).
- Built-in BM25 relevance ranking.
- Incremental indexing: checks file mtime & size to only re-index modified files.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import sqlite3
import time
from typing import List, Dict, Any, Optional, Tuple

from tokensafe.context_index import (
    WAL_SIZE_LIMIT_BYTES,
    _ensure_line_spans,
    delete_line_rows,
    index_db_path,
    insert_line_rows,
)
from tokensafe.paths import resolve_data_dir

from tokensafe.repo_layout import (
    CODE_EXTS as _BASE_CODE_EXTS,
    DEFAULT_IGNORED_DIRS,
    IGNORED_EXTS as _BASE_IGNORED_EXTS,
    split_lines,
)

# Ignored directories and extensions reused for clean index
IGNORED_DIRS = set(DEFAULT_IGNORED_DIRS)

IGNORED_EXTS = set(_BASE_IGNORED_EXTS)

CODE_EXTS = set(_BASE_CODE_EXTS)


from tokensafe.paths import resolve_data_dir, ensure_tokensafe_gitignore
from tokensafe.call_context import check_cancelled


def _resolve_fts_db_path(project_root: str) -> str:
    """Path of the unified index that stores the line corpus.

    Kept as a function because callers (and tests) assert that the corpus
    never lands inside the project working tree.
    """
    return index_db_path(project_root)


class CodeFTSIndex:
    """SQLite FTS5 Full-Text Code Search Index with BM25 Ranking."""

    def __init__(self, project_root: str, db_path: Optional[str] = None):
        self.project_root = os.path.abspath(project_root)
        self.db_path = db_path or _resolve_fts_db_path(self.project_root)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            con.execute("PRAGMA journal_mode = WAL;")
            con.execute("PRAGMA synchronous = NORMAL;")
            con.execute(f"PRAGMA journal_size_limit = {WAL_SIZE_LIMIT_BYTES};")
        except Exception:
            con.close()
            raise
        return con

    def _init_db(self):
        try:
            con = self._get_connection()
            try:
                with con:
                    con.execute("""
                        CREATE TABLE IF NOT EXISTS file_meta (
                            rel_path TEXT PRIMARY KEY,
                            mtime REAL,
                            size INTEGER
                        );
                    """)
                    table_check = con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='code_lines';"
                    ).fetchone()
                    if not table_check:
                        try:
                            con.execute("""
                                CREATE VIRTUAL TABLE code_lines USING fts5(
                                    rel_path,
                                    line_no UNINDEXED,
                                    content,
                                    tokenize = "trigram"
                                );
                            """)
                        except sqlite3.OperationalError:
                            con.execute("""
                                CREATE VIRTUAL TABLE code_lines USING fts5(
                                    rel_path,
                                    line_no UNINDEXED,
                                    content,
                                    tokenize = "unicode61"
                                );
                            """)
                    # Per-file rowid spans: deletes skip the full FTS5 scan.
                    _ensure_line_spans(con)
            finally:
                con.close()
        except Exception as _ts_exc:
            _ts_record_swallowed('fts_index', _ts_exc)

    def index_files(self, max_files: int = 5000, max_file_size_bytes: int = 512 * 1024) -> Dict[str, Any]:
        """
        Incrementally scans the project directory and updates the FTS5 index.
        Returns indexing statistics.
        """
        t0 = time.time()
        scanned_files = 0
        updated_files = 0
        indexed_lines = 0
        pending_files = 0

        con = self._get_connection()
        try:
            with con:
                # Load existing metadata
                cur = con.execute("SELECT rel_path, mtime, size FROM file_meta;")
                known_meta = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
                found_paths = set()

                files_to_index = []

                for root, dirs, files in os.walk(self.project_root):
                    check_cancelled()  # cooperative: stops a cancelled/timed-out tools/call
                    dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".")]
                    for f in files:
                        ext = os.path.splitext(f)[1].lower()
                        if ext in IGNORED_EXTS or (ext not in CODE_EXTS and not f.startswith("Dockerfile")):
                            continue

                        full_path = os.path.join(root, f)
                        rel_path = os.path.relpath(full_path, self.project_root)
                        scanned_files += 1

                        try:
                            stat_res = os.stat(full_path)
                            f_mtime = stat_res.st_mtime
                            f_size = stat_res.st_size
                        except OSError:
                            continue

                        # Over the cap it is not indexed; leaving it out of
                        # found_paths prunes rows from when it was smaller.
                        if f_size > max_file_size_bytes:
                            continue
                        found_paths.add(rel_path)

                        prev = known_meta.get(rel_path)
                        if prev and abs(prev[0] - f_mtime) < 0.001 and prev[1] == f_size:
                            continue  # File unchanged

                        if len(files_to_index) < max_files:
                            files_to_index.append((rel_path, full_path, f_mtime, f_size))
                        else:
                            pending_files += 1

                # Index modified/new files in batches
                for rel_path, full_path, f_mtime, f_size in files_to_index:
                    check_cancelled()  # cooperative: stops a cancelled/timed-out tools/call
                    try:
                        with open(full_path, "r", encoding="utf-8", errors="replace") as fp:
                            lines = split_lines(fp.read())
                    except Exception as _ts_exc:
                        _ts_record_swallowed('fts_index', _ts_exc)
                        continue

                    # Remove previous lines for this file
                    cur = con.cursor()
                    delete_line_rows(cur, rel_path)

                    # Insert lines with content (bounded to avoid huge minified/base64 lines)
                    line_batch = [
                        (rel_path, idx + 1, line[:2000])
                        for idx, line in enumerate(lines)
                        if line.strip() and len(line) <= 10000
                    ]
                    insert_line_rows(cur, rel_path, line_batch)
                    indexed_lines += len(line_batch)

                    con.execute(
                        "INSERT OR REPLACE INTO file_meta (rel_path, mtime, size) VALUES (?, ?, ?);",
                        (rel_path, f_mtime, f_size)
                    )
                    updated_files += 1

                # Prune deleted files
                deleted_paths = set(known_meta.keys()) - found_paths
                if deleted_paths:
                    cur = con.cursor()
                    for del_path in deleted_paths:
                        delete_line_rows(cur, del_path)
                        con.execute("DELETE FROM file_meta WHERE rel_path = ?;", (del_path,))

                con.commit()
        finally:
            con.close()

        duration_ms = (time.time() - t0) * 1000
        return {
            "scanned_files": scanned_files,
            "updated_files": updated_files,
            "pending_files": pending_files,
            "indexed_lines": indexed_lines,
            "pruned_files": len(deleted_paths) if deleted_paths else 0,
            "duration_ms": duration_ms
        }

    def refresh(self, max_changed: int = 100) -> bool:
        """Re-indexes edited, new and deleted files before an answer is read.

        Edits made outside TokenSafe never reached the index, so a search could
        report text that is gone, at line numbers that had moved. An unchanged
        tree costs one stat walk (about 10 ms per 1,000 files). Returns False
        when the index was never built or is still behind: the caller must then
        read the disk. A large change is caught up over several calls.
        """
        if not self.indexed_file_count():
            return False
        try:
            return not self.index_files(max_files=max_changed)["pending_files"]
        except (sqlite3.Error, OSError) as exc:
            _ts_record_swallowed('fts_index', exc)
            return False

    def indexed_file_count(self) -> int:
        """Distinct files in the index (0 when it was never built)."""
        try:
            with self._get_connection() as con:
                row = con.execute("SELECT COUNT(*) FROM file_meta").fetchone()
                return int(row[0] or 0) if row else 0
        except Exception:
            return 0

    def search(
        self,
        query: str,
        limit: int = 25,
        path_filter: Optional[str] = None,
        loose: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Performs BM25-ranked full-text search over line CONTENT only.
        Returns matching lines with relevance ranking.

        MATCH is scoped to the `content` column on purpose: rel_path is indexed
        too, so an unscoped `code_lines MATCH '"OumvSandbox.php"'` matched every
        line of that file through its path and ranked the shortest junk lines
        (`*`, `{`, `}`) first. Path lookups belong to `search_paths`.
        """
        clean_q = query.strip()
        if not clean_q:
            return []

        # Format FTS5 query, scoped to the content column so a filename query
        # never matches every line of that file through its rel_path.
        # If query has spaces, search as a phrase or AND expression
        escaped_q = clean_q.replace('"', '""')
        fts_query = f'content : "{escaped_q}"'

        def _escape_like(val: str) -> str:
            return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        results = []
        try:
            con = self._get_connection()
            try:
                if path_filter:
                    sql = """
                        SELECT rel_path, line_no, content, bm25(code_lines) AS rank
                        FROM code_lines
                        WHERE code_lines MATCH ? AND rel_path LIKE ? ESCAPE '\\'
                        ORDER BY rank
                        LIMIT ?;
                    """
                    cur = con.execute(sql, (fts_query, f"%{_escape_like(path_filter)}%", limit))
                else:
                    sql = """
                        SELECT rel_path, line_no, content, bm25(code_lines) AS rank
                        FROM code_lines
                        WHERE code_lines MATCH ?
                        ORDER BY rank
                        LIMIT ?;
                    """
                    cur = con.execute(sql, (fts_query, limit))

                for row in cur.fetchall():
                    results.append({
                        "file": row[0],
                        "line": row[1],
                        "content": row[2].strip(),
                        "bm25_rank": row[3]
                    })

                # Phrase search can miss when the user types several loose words.
                # Strictly additive retry: AND of individually quoted terms —
                # only runs when the exact-phrase pass returned nothing.
                # ``loose=False`` keeps the caller's query a literal phrase.
                if loose and not results and " " in clean_q.strip():
                    and_query = " AND ".join(
                        f'content : "{term.replace(chr(34), chr(34) * 2)}"'
                        for term in clean_q.split()
                    )
                    params2 = ([f"%{_escape_like(path_filter)}%"] if path_filter else []) + [limit]
                    cur = con.execute(sql, (and_query, *params2))
                    for row in cur.fetchall():
                        results.append({
                            "file": row[0],
                            "line": row[1],
                            "content": row[2].strip(),
                            "bm25_rank": row[3]
                        })
            except sqlite3.OperationalError:
                # If trigram MATCH fails (e.g. query < 3 chars), fallback to escaped LIKE
                escaped_q_like = f"%{_escape_like(clean_q)}%"
                if path_filter:
                    like_sql = """
                        SELECT rel_path, line_no, content, 0.0 AS rank
                        FROM code_lines
                        WHERE content LIKE ? ESCAPE '\\' AND rel_path LIKE ? ESCAPE '\\'
                        LIMIT ?;
                    """
                    cur = con.execute(like_sql, (escaped_q_like, f"%{_escape_like(path_filter)}%", limit))
                else:
                    like_sql = """
                        SELECT rel_path, line_no, content, 0.0 AS rank
                        FROM code_lines
                        WHERE content LIKE ? ESCAPE '\\'
                        LIMIT ?;
                    """
                    cur = con.execute(like_sql, (escaped_q_like, limit))
                for row in cur.fetchall():
                    results.append({
                        "file": row[0],
                        "line": row[1],
                        "content": row[2].strip(),
                        "bm25_rank": 0.0
                    })
            finally:
                con.close()
        except Exception:
            return []

        return results

    def search_paths(
        self,
        query: str,
        limit: int = 25,
        path_filter: Optional[str] = None
    ) -> List[str]:
        """Files whose rel_path contains ``query`` (case-insensitive).

        One row per file (not per line — rel_path repeats on every line row),
        ranked exact-path first, then path-suffix matches, then substring
        matches, with shorter paths ahead of nested ones. Uses file_meta with
        LIKE rather than a trigram MATCH so dots, underscores, slashes and
        case stay literal.
        """
        clean_q = query.strip().replace("\\", "/").lower()
        if not clean_q:
            return []

        def _escape_like(val: str) -> str:
            return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        q_like = _escape_like(clean_q)
        exact = clean_q
        suffix = f"%/{q_like}"
        contains = f"%{q_like}%"
        sql = """
            SELECT rel_path FROM file_meta
            WHERE LOWER(REPLACE(rel_path, '\\', '/')) LIKE ? ESCAPE '\\'
            ORDER BY
              CASE
                WHEN LOWER(REPLACE(rel_path, '\\', '/')) = ? THEN 0
                WHEN LOWER(REPLACE(rel_path, '\\', '/')) LIKE ? ESCAPE '\\' THEN 1
                ELSE 2
              END,
              LENGTH(rel_path), rel_path
            LIMIT ?;
        """
        params: List[Any] = [contains, exact, suffix]
        if path_filter:
            sql = sql.replace(
                "ORDER BY", "AND rel_path LIKE ? ESCAPE '\\'\n            ORDER BY", 1
            )
            params.insert(1, f"%{_escape_like(path_filter)}%")
        params.append(limit)
        try:
            con = self._get_connection()
            try:
                cur = con.execute(sql, tuple(params))
                return [row[0] for row in cur.fetchall()]
            except sqlite3.OperationalError:
                # Older indexes without file_meta rows / schema: derive from
                # code_lines rel_path, one row per file.
                fallback_sql = (
                    "SELECT DISTINCT rel_path FROM code_lines "
                    "WHERE LOWER(rel_path) LIKE ? ESCAPE '\\' "
                    "ORDER BY LENGTH(rel_path), rel_path LIMIT ?;"
                )
                params_fb: List[Any] = [contains]
                if path_filter:
                    fallback_sql = (
                        "SELECT DISTINCT rel_path FROM code_lines "
                        "WHERE LOWER(rel_path) LIKE ? ESCAPE '\\' "
                        "AND rel_path LIKE ? ESCAPE '\\' "
                        "ORDER BY LENGTH(rel_path), rel_path LIMIT ?;"
                    )
                    params_fb.append(f"%{_escape_like(path_filter)}%")
                params_fb.append(limit)
                cur = con.execute(fallback_sql, tuple(params_fb))
                return [row[0] for row in cur.fetchall()]
            finally:
                con.close()
        except Exception:
            return []

    def clear(self):
        """Clears the text corpus; graph rows in the same file stay intact."""
        try:
            with self._get_connection() as con:
                con.execute("DELETE FROM code_lines")
                con.execute("DELETE FROM file_meta")
                try:
                    con.execute("DELETE FROM code_line_spans")
                except sqlite3.OperationalError:
                    pass  # spans table never created: nothing to clear
        except Exception as _ts_exc:
            _ts_record_swallowed('fts_index', _ts_exc)
