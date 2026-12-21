"""Session-scoped raw file baselines for diff-on-change reads.

`smart_read_file(path, diff_since=...)` needs the raw bytes the caller saw last
time. The firewall cache stores the *rendered* text (a skeleton, a slice, or a
truncated body), and `file_state` stores only a hash, so neither can serve as a
diff base. This table keeps the last plain read's raw text per session.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import time
from typing import Any, Dict, Optional

MAX_CONTENT_BYTES = 128 * 1024
MAX_ROWS_PER_SESSION = 200
MAX_TOTAL_BYTES = 16 * 1024 * 1024

_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS file_read_baselines (
    session_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (session_id, file_path)
)
"""


def enabled() -> bool:
    """Return True unless read-baseline tracking is disabled by env."""
    return os.environ.get("TOKENSAFE_READ_BASELINE", "1").strip().lower() not in (
        "0", "off", "false", "no", "disabled",
    )


def _tracker(tracker: Optional[Any] = None):
    if tracker is not None:
        return tracker
    from tokensafe.metrics import MetricsTracker

    return MetricsTracker()


def _ensure_table(tracker) -> None:
    with tracker._get_connection() as conn:
        conn.execute(_TABLE_SQL)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_read_baselines_created "
            "ON file_read_baselines(created_at)"
        )


def _abs(path: str) -> str:
    # realpath, not abspath: macOS reports the same file as /var/... on one
    # call and /private/var/... on the next (the stale-edit-guard lesson),
    # and two keys for one file make an edit look like a missed read.
    return os.path.realpath(os.path.abspath(str(path or "")))


def store(
    session_id: str,
    path: str,
    content: str,
    mtime_ns: int = 0,
    sha256: str = "",
    tracker: Optional[Any] = None,
) -> bool:
    """Upsert the raw baseline for one file; False when skipped."""
    if not enabled() or not session_id or not path or content is None:
        return False
    blob = str(content)
    size = len(blob.encode("utf-8", "replace"))
    if size > MAX_CONTENT_BYTES:
        return False
    try:
        tracker = _tracker(tracker)
        _ensure_table(tracker)
        with tracker._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO file_read_baselines
                    (session_id, file_path, mtime_ns, size, sha256, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, file_path) DO UPDATE SET
                    mtime_ns=excluded.mtime_ns,
                    size=excluded.size,
                    sha256=excluded.sha256,
                    content=excluded.content,
                    created_at=excluded.created_at
                """,
                (
                    str(session_id),
                    _abs(path),
                    int(mtime_ns or 0),
                    size,
                    str(sha256 or ""),
                    blob,
                    int(time.time()),
                ),
            )
            _prune_session(conn, str(session_id))
            _prune_total(conn)
        return True
    except Exception:
        return False


def get(session_id: str, path: str, tracker: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """Return the stored baseline row for (session, file), if any."""
    if not enabled() or not session_id or not path:
        return None
    try:
        tracker = _tracker(tracker)
        _ensure_table(tracker)
        with tracker._get_connection() as conn:
            row = conn.execute(
                "SELECT mtime_ns, size, sha256, content, created_at "
                "FROM file_read_baselines WHERE session_id = ? AND file_path = ?",
                (str(session_id), _abs(path)),
            ).fetchone()
        if row is None:
            return None
        if isinstance(row, dict):
            return dict(row)
        return {
            "mtime_ns": row[0],
            "size": row[1],
            "sha256": row[2],
            "content": row[3],
            "created_at": row[4],
        }
    except Exception:
        return None


def was_read(session_id: str, path: str, tracker: Optional[Any] = None) -> bool:
    """Cheap read-history probe used by the blast-radius hint."""
    if not session_id or not path:
        return False
    try:
        tracker = _tracker(tracker)
        _ensure_table(tracker)
        with tracker._get_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM file_read_baselines WHERE session_id = ? AND file_path = ? LIMIT 1",
                (str(session_id), _abs(path)),
            ).fetchone()
        return row is not None
    except Exception:
        return False


def _prune_session(conn, session_id: str) -> None:
    try:
        conn.execute(
            """
            DELETE FROM file_read_baselines
            WHERE session_id = ?
              AND file_path NOT IN (
                  SELECT file_path FROM file_read_baselines
                  WHERE session_id = ?
                  ORDER BY created_at DESC
                  LIMIT ?
              )
            """,
            (session_id, session_id, MAX_ROWS_PER_SESSION),
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('read_baseline', _ts_exc)


def _prune_total(conn) -> None:
    try:
        row = conn.execute("SELECT COALESCE(SUM(size), 0) FROM file_read_baselines").fetchone()
        total = int((row[0] if row else 0) or 0)
        if total <= MAX_TOTAL_BYTES:
            return
        target = int(MAX_TOTAL_BYTES * 0.75)
        while total > target:
            oldest = conn.execute(
                "SELECT session_id, file_path, size FROM file_read_baselines "
                "ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
            if oldest is None:
                break
            conn.execute(
                "DELETE FROM file_read_baselines WHERE session_id = ? AND file_path = ?",
                (oldest[0], oldest[1]),
            )
            total -= int(oldest[2] or 0)
    except Exception as _ts_exc:
        _ts_record_swallowed('read_baseline', _ts_exc)
