"""Append-only local store for Review Gatekeeper decisions and outcomes.

Layout (outside the repository)::

    <data_dir>/review/<repo-slug>/
        decisions.ndjson      # hash-chained, append-only source of truth
        outcomes.ndjson       # append-only outcome events
        review.db             # rebuildable SQLite index for queries

The cloud copy (Team) is written by ``review_audit``/the GitHub App; this store
is the self-hosted source and the write-ahead buffer. Nothing here executes
repository code.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional

from tokensafe.review_contracts import (
    decision_core,
    new_outcome_id,
    verify_chain,
    wrap_decision,
)

_SLUG_RE = re.compile(r"[^a-z0-9._-]+")


def _slug(value: str) -> str:
    return _SLUG_RE.sub("-", str(value or "").strip().lower()).strip("-") or "repo"


def review_data_root() -> str:
    override = (os.environ.get("TOKENSAFE_REVIEW_DATA_DIR") or "").strip()
    if override:
        return os.path.abspath(override)
    try:
        from tokensafe.paths import resolve_data_dir

        return os.path.join(resolve_data_dir(), "review")
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".tokensafe", "review")


class ReviewStore:
    """One store per repository slug; safe for concurrent hook/webhook threads."""

    def __init__(self, repo: str, root: Optional[str] = None):
        self.repo = str(repo or "repo")
        self.slug = _slug(self.repo)
        self.root = os.path.abspath(root or review_data_root())
        self.dir = os.path.join(self.root, self.slug)
        os.makedirs(self.dir, exist_ok=True)
        self.decisions_path = os.path.join(self.dir, "decisions.ndjson")
        self.outcomes_path = os.path.join(self.dir, "outcomes.ndjson")
        self.db_path = os.path.join(self.dir, "review.db")
        self._lock_path = os.path.join(self.dir, ".store.lock")
        self._lock = threading.RLock()
        self._init_db()

    @contextlib.contextmanager
    def _cross_process_lock(self):
        # Re-entrant: flock on a second descriptor of the same file would
        # deadlock against ourselves, so only the outermost entry locks.
        with self._lock:
            depth = getattr(self, "_lock_depth", 0)
            if depth > 0:
                self._lock_depth = depth + 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                return
            fh = None
            self._lock_depth = 1
            try:
                os.makedirs(self.dir, exist_ok=True)
                fh = open(self._lock_path, "w", encoding="utf-8")
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                except Exception:
                    pass
                yield
            finally:
                self._lock_depth = 0
                if fh is not None:
                    try:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except Exception:
                        pass
                    with contextlib.suppress(OSError):
                        fh.close()

    # -- infrastructure -------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    @contextlib.contextmanager
    def _connection(self):
        """Commit-or-rollback context that also closes the handle."""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS decisions (
                    decision_id TEXT PRIMARY KEY,
                    ts INTEGER NOT NULL,
                    repo TEXT NOT NULL,
                    pr INTEGER NOT NULL DEFAULT 0,
                    tier TEXT NOT NULL DEFAULT '',
                    stage TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL DEFAULT '',
                    policy_hash TEXT NOT NULL DEFAULT '',
                    evaluator TEXT NOT NULL DEFAULT '',
                    prev_hash TEXT NOT NULL DEFAULT '',
                    entry_hash TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_decisions_repo_ts ON decisions(repo, ts);
                CREATE TABLE IF NOT EXISTS outcomes (
                    decision_id TEXT PRIMARY KEY,
                    outcome_id TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    pr INTEGER NOT NULL DEFAULT 0,
                    tier TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'merged',
                    merged_at INTEGER NOT NULL DEFAULT 0,
                    reverted INTEGER NOT NULL DEFAULT 0,
                    hotfix INTEGER NOT NULL DEFAULT 0,
                    incident INTEGER NOT NULL DEFAULT 0,
                    returned INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_outcomes_repo_tier ON outcomes(repo, tier);
                CREATE INDEX IF NOT EXISTS idx_outcomes_repo_merged ON outcomes(repo, merged_at);
                CREATE TABLE IF NOT EXISTS pr_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo TEXT NOT NULL,
                    pr INTEGER NOT NULL DEFAULT 0,
                    kind TEXT NOT NULL DEFAULT '',
                    ts INTEGER NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pr_events_repo_pr ON pr_events(repo, pr);
                """
            )
            try:
                # Additive migration for stores created before calibration landed.
                conn.execute("ALTER TABLE outcomes ADD COLUMN merged_at INTEGER NOT NULL DEFAULT 0;")
            except sqlite3.OperationalError:
                pass

    def _append_line(self, path: str, payload: Dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

    # -- decisions -------------------------------------------------------
    def last_decision_hash(self) -> str:
        with self._cross_process_lock():
            if not os.path.isfile(self.decisions_path):
                return ""
            last = ""
            try:
                with open(self.decisions_path, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    if size <= 0:
                        return ""
                    pos = max(0, size - 8192)
                    while True:
                        fh.seek(pos)
                        chunk = fh.read(size - pos)
                        lines = [ln.strip() for ln in chunk.decode("utf-8", "replace").splitlines() if ln.strip()]
                        if pos == 0:
                            last = lines[-1] if lines else ""
                            break
                        if len(lines) >= 2:
                            last = lines[-1]
                            break
                        next_pos = max(0, pos - 16384)
                        if next_pos == pos:
                            last = lines[-1] if lines else ""
                            break
                        pos = next_pos
            except OSError:
                return ""
            if not last:
                return ""
            try:
                return str(json.loads(last).get("entry_hash") or "")
            except json.JSONDecodeError:
                return ""

    def append_decision(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Chain and persist one decision; idempotent on ``decision_id``."""
        with self._cross_process_lock():
            existing = self.get_decision(str(record.get("decision_id") or ""))
            if existing:
                return existing
            chained = wrap_decision(record, self.last_decision_hash())
            self._append_line(self.decisions_path, chained)
            with self._connection() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO decisions "
                    "(decision_id, ts, repo, pr, tier, stage, action, policy_hash, evaluator, prev_hash, entry_hash, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
                    (
                        chained["decision_id"],
                        int(chained.get("ts") or 0),
                        str(chained.get("repo") or self.repo),
                        int(chained.get("pr") or 0),
                        str(chained.get("tier") or ""),
                        str(chained.get("stage") or ""),
                        str(chained.get("action") or ""),
                        str(chained.get("policy_hash") or ""),
                        str(chained.get("evaluator") or ""),
                        str(chained.get("prev_hash") or ""),
                        str(chained.get("entry_hash") or ""),
                        json.dumps(chained, ensure_ascii=False, sort_keys=True),
                    ),
                )
            return chained

    def get_decision(self, decision_id: str) -> Dict[str, Any]:
        if not decision_id:
            return {}
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT payload FROM decisions WHERE decision_id = ?;", (decision_id,)
            ).fetchone()
        if not row:
            return {}
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            return {}

    def find_decision(self, pr: int, head_sha: str = "") -> Dict[str, Any]:
        """Latest decision for a PR (optionally pinned to a head SHA)."""
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT payload FROM decisions WHERE repo = ? AND pr = ? ORDER BY ts DESC;",
                (self.repo, int(pr or 0)),
            ).fetchall()
        for (payload,) in rows:
            try:
                record = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if not head_sha or str(record.get("head_sha") or "") == head_sha:
                return record
        return {}

    def recent_outcomes(self, since: int = 0) -> List[Dict[str, Any]]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT payload FROM outcomes WHERE repo = ? AND merged_at >= ? ORDER BY merged_at DESC LIMIT 500;",
                (self.repo, int(since or 0)),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for (payload,) in rows:
            try:
                out.append(json.loads(payload))
            except json.JSONDecodeError:
                continue
        return out

    def decisions(self, limit: int = 200) -> List[Dict[str, Any]]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT payload FROM decisions ORDER BY rowid DESC LIMIT ?;",
                (max(1, int(limit)),),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for (payload,) in rows:
            try:
                out.append(json.loads(payload))
            except json.JSONDecodeError:
                continue
        return out

    def verify(self) -> List[str]:
        """Re-read the NDJSON chain and verify every link."""
        records: List[Dict[str, Any]] = []
        with self._lock:
            if not os.path.isfile(self.decisions_path):
                return []
            try:
                with open(self.decisions_path, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            records.append(json.loads(line))
                        except json.JSONDecodeError:
                            records.append({})
            except OSError as exc:
                return [f"cannot read decisions: {exc}"]
        return verify_chain(records)

    def chain_head(self) -> str:
        return self.last_decision_hash()[:16]

    # -- outcomes --------------------------------------------------------
    def upsert_outcome(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """One current outcome per decision; events are appended for history."""
        record = dict(record)
        record.setdefault("outcome_id", new_outcome_id())
        record["updated_at"] = int(record.get("updated_at") or time.time())
        with self._lock:
            self._append_line(self.outcomes_path, record)
            with self._connection() as conn:
                conn.execute(
                    "INSERT INTO outcomes "
                    "(decision_id, outcome_id, repo, pr, tier, state, merged_at, reverted, hotfix, incident, returned, updated_at, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(decision_id) DO UPDATE SET "
                    "outcome_id=excluded.outcome_id, state=excluded.state, merged_at=excluded.merged_at, "
                    "reverted=excluded.reverted, hotfix=excluded.hotfix, incident=excluded.incident, "
                    "returned=excluded.returned, updated_at=excluded.updated_at, payload=excluded.payload;",
                    (
                        str(record.get("decision_id") or ""),
                        str(record.get("outcome_id") or ""),
                        str(record.get("repo") or self.repo),
                        int(record.get("pr") or 0),
                        str(record.get("tier") or ""),
                        str(record.get("state") or "merged"),
                        int(record.get("merged_at") or 0),
                        int(bool(record.get("reverted"))),
                        int(bool(record.get("hotfix"))),
                        int(bool(record.get("incident"))),
                        int(bool(record.get("returned"))),
                        int(record.get("updated_at") or 0),
                        json.dumps(record, ensure_ascii=False, sort_keys=True),
                    ),
                )
        return record

    def get_outcome(self, decision_id: str) -> Dict[str, Any]:
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT payload FROM outcomes WHERE decision_id = ?;", (decision_id,)
            ).fetchone()
        if not row:
            return {}
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            return {}

    def outcomes(self, limit: int = 500, tier: str = "") -> List[Dict[str, Any]]:
        query = "SELECT payload FROM outcomes"
        params: List[Any] = []
        if tier:
            query += " WHERE tier = ?"
            params.append(tier)
        query += " ORDER BY updated_at DESC LIMIT ?;"
        params.append(max(1, int(limit)))
        with self._lock, self._connection() as conn:
            rows = conn.execute(query, params).fetchall()
        out: List[Dict[str, Any]] = []
        for (payload,) in rows:
            try:
                out.append(json.loads(payload))
            except json.JSONDecodeError:
                continue
        return out

    # -- PR events (ROI counting) ---------------------------------------
    def record_pr_event(self, pr: int, kind: str, payload: Dict[str, Any]) -> None:
        with self._lock, self._connection() as conn:
            conn.execute(
                "INSERT INTO pr_events (repo, pr, kind, ts, payload) VALUES (?, ?, ?, ?, ?);",
                (
                    self.repo,
                    int(pr or 0),
                    str(kind or ""),
                    int(time.time()),
                    json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
                ),
            )

    def pr_events(self, pr: int) -> List[Dict[str, Any]]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT kind, ts, payload FROM pr_events WHERE repo = ? AND pr = ? ORDER BY id;",
                (self.repo, int(pr or 0)),
            ).fetchall()
        events: List[Dict[str, Any]] = []
        for kind, ts, payload in rows:
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                parsed = {}
            events.append({"kind": kind, "ts": ts, "payload": parsed})
        return events

    # -- calibration helpers --------------------------------------------
    def merged_decisions(self, limit: int = 5000) -> List[Dict[str, Any]]:
        """Decisions that were actually merged (outcome exists and state=merged)."""
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT d.payload FROM decisions d JOIN outcomes o ON o.decision_id = d.decision_id "
                "WHERE o.state = 'merged' ORDER BY d.ts DESC LIMIT ?;",
                (max(1, int(limit)),),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for (payload,) in rows:
            try:
                out.append(json.loads(payload))
            except json.JSONDecodeError:
                continue
        return out

    def summary(self) -> Dict[str, Any]:
        with self._lock, self._connection() as conn:
            counts = {
                row[0]: int(row[1])
                for row in conn.execute(
                    "SELECT tier, COUNT(*) FROM decisions GROUP BY tier;"
                ).fetchall()
            }
            merged = int(conn.execute("SELECT COUNT(*) FROM outcomes WHERE state = 'merged';").fetchone()[0])
            dirty = int(
                conn.execute(
                    "SELECT COUNT(*) FROM outcomes WHERE state='merged' "
                    "AND (reverted=1 OR hotfix=1 OR incident=1);"
                ).fetchone()[0]
            )
        return {
            "repo": self.repo,
            "decisions": sum(counts.values()),
            "by_tier": counts,
            "merged": merged,
            "dirty_merges": dirty,
            "chain_head": self.chain_head(),
            "chain_ok": not self.verify(),
        }
