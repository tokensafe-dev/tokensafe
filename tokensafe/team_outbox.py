"""Durable outbox for team cache writes (audit §6).

A detached thread per put meant one TLS connection per entry and lost entries
when the process died mid-flight. Puts now land in a SQLite outbox and a single
long-lived flusher batches up to 16 entries per
``POST /api/team/cache/batch``; transient failures stay queued with exponential
backoff, and permanently rejected entries are dropped instead of retried
forever.

Degrades to the old direct-thread path when the outbox cannot be opened
(read-only home), so a locked-down machine keeps working.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.oumv_home import tokensafe_home
from tokensafe.ssl_context import shared_ssl_context

__all__ = [
    "BATCH_SIZE",
    "db_path",
    "enqueue",
    "ensure_flusher",
    "flush",
    "pending_count",
]

BATCH_SIZE = 16
FLUSH_INTERVAL = 15.0
DEBOUNCE = 0.20
MAX_ATTEMPTS = 8
MAX_ROWS = 512
MAX_BACKOFF = 300.0

_lock = threading.Lock()
_flush_lock = threading.Lock()
_flusher: Optional[threading.Thread] = None
_wake = threading.Event()
_disabled = False


def db_path() -> str:
    data_dir = os.environ.get("TOKENSAFE_DATA_DIR") or os.path.join(tokensafe_home(), "data")
    return os.path.join(data_dir, "team_outbox.db")


def _connect() -> Optional[sqlite3.Connection]:
    try:
        path = db_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        conn = sqlite3.connect(path, timeout=2.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS outbox (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   created_at REAL NOT NULL,
                   next_attempt_at REAL NOT NULL,
                   attempts INTEGER NOT NULL DEFAULT 0,
                   payload TEXT NOT NULL
               );"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox(next_attempt_at, id);"
        )
        return conn
    except Exception:
        return None


def enqueue(payload: Dict[str, Any]) -> bool:
    """Queues one entry. Returns False when the outbox is unavailable."""
    conn = _connect()
    if conn is None:
        return False
    try:
        now = time.time()
        with conn:
            conn.execute(
                "INSERT INTO outbox (created_at, next_attempt_at, attempts, payload) VALUES (?, ?, 0, ?);",
                (now, now, json.dumps(payload, ensure_ascii=False)),
            )
            # Bound the queue: a week-long outage must not fill the disk with
            # entries nobody will ever read.
            count = conn.execute("SELECT COUNT(*) FROM outbox;").fetchone()[0]
            overflow = count - MAX_ROWS
            if overflow > 0:
                conn.execute(
                    "DELETE FROM outbox WHERE id IN (SELECT id FROM outbox ORDER BY id ASC LIMIT ?);",
                    (overflow,),
                )
        return True
    except Exception:
        return False
    finally:
        conn.close()


def pending_count() -> int:
    conn = _connect()
    if conn is None:
        return 0
    try:
        return int(conn.execute("SELECT COUNT(*) FROM outbox;").fetchone()[0])
    except Exception:
        return 0
    finally:
        conn.close()


def _due(limit: int) -> List[Tuple[int, int, Dict[str, Any]]]:
    conn = _connect()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT id, attempts, payload FROM outbox WHERE next_attempt_at <= ? ORDER BY id ASC LIMIT ?;",
            (time.time(), limit),
        ).fetchall()
        return [(int(r[0]), int(r[1]), json.loads(r[2])) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def _settle(acks: List[int], retry: List[Tuple[int, int]], drop: List[Tuple[int, int]]) -> None:
    conn = _connect()
    if conn is None:
        return
    now = time.time()
    try:
        with conn:
            if acks:
                conn.executemany("DELETE FROM outbox WHERE id = ?;", [(i,) for i in acks])
            for entry_id, attempts in retry:
                delay = min(MAX_BACKOFF, 2.0 ** min(attempts, 8))
                conn.execute(
                    "UPDATE outbox SET attempts = ?, next_attempt_at = ? WHERE id = ?;",
                    (attempts, now + delay, entry_id),
                )
            if drop:
                conn.executemany("DELETE FROM outbox WHERE id = ?;", [(i,) for i, _ in drop])
    except Exception as _ts_exc:
        _ts_record_swallowed('team_outbox', _ts_exc)
    finally:
        conn.close()


def _signed_payloads(entries: List[Tuple[int, int, Dict[str, Any]]], cloud_url: str,
                     lic_key: str) -> List[Dict[str, Any]]:
    from tokensafe.team_signing import TeamSigning

    payloads: List[Dict[str, Any]] = []
    for _entry_id, _attempts, payload in entries:
        body = {
            "type": payload.get("type"),
            "hash": payload.get("hash"),
            "value": payload.get("value"),
            "tokens_saved": int(payload.get("tokens_saved") or 0),
        }
        try:
            body.update(TeamSigning.sign_entry(
                cloud_url, lic_key, body["type"], body["hash"], body["value"], body["tokens_saved"]))
        except Exception as _ts_exc:
            _ts_record_swallowed('team_outbox', _ts_exc)
        payloads.append(body)
    return payloads


def drop_all() -> int:
    """Drops every queued entry; used when team-cache consent is revoked."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn:
            count = conn.execute("SELECT COUNT(*) FROM outbox;").fetchone()[0]
            conn.execute("DELETE FROM outbox;")
        return int(count or 0)
    except Exception:
        return 0
    finally:
        conn.close()


def flush(cloud_url: Optional[str] = None, lic_key: Optional[str] = None) -> Dict[str, int]:
    """Sends due entries in batches. Returns {sent, acked, retried, dropped}.

    Serialized: the flusher and an explicit caller must not both send the same
    due rows.
    """
    with _flush_lock:
        return _flush_locked(cloud_url=cloud_url, lic_key=lic_key)


def _flush_locked(cloud_url: Optional[str] = None, lic_key: Optional[str] = None) -> Dict[str, int]:
    stats = {"sent": 0, "acked": 0, "retried": 0, "dropped": 0}
    from tokensafe.team_cache import TeamCache
    from tokensafe.team_cloud import TeamCloudPolicy

    if not TeamCloudPolicy.effective_any():
        return stats

    if not lic_key:
        is_team, resolved = TeamCache._is_team_tier()
        if not is_team:
            return stats
        lic_key = resolved
    if not cloud_url:
        cloud_url = TeamCache._get_cloud_url()
    if TeamCache._is_in_cooldown(cloud_url, "put"):
        return stats

    while True:
        entries = _due(BATCH_SIZE)
        if not entries:
            return stats
        allowed_entries = [entry for entry in entries if TeamCloudPolicy.effective_for_type(entry[2].get("type"))]
        allowed_ids = {entry[0] for entry in allowed_entries}
        blocked_entries = [entry for entry in entries if entry[0] not in allowed_ids]
        if blocked_entries:
            _settle([], [], [(entry_id, attempts + 1) for entry_id, attempts, _ in blocked_entries])
            stats["dropped"] += len(blocked_entries)
        if not allowed_entries:
            continue
        entries = allowed_entries
        payloads = _signed_payloads(entries, cloud_url, lic_key)
        req = urllib.request.Request(
            "%s/api/team/cache/batch" % cloud_url.rstrip("/"),
            data=json.dumps({"entries": payloads}).encode("utf-8"),
            headers={
                "Authorization": "Bearer %s" % lic_key,
                "Content-Type": "application/json",
                "User-Agent": "TokenSafe-TeamCache/1.0",
            },
        )
        stats["sent"] += len(payloads)
        try:
            with urllib.request.urlopen(req, timeout=3.0, context=shared_ssl_context()) as resp:
                data = json.loads(resp.read(1_048_576).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 403, 413):
                # 400/413: the server rejected this batch outright. 403: the
                # owner disabled Team Cloud or this feature; drop the batch
                # instead of retrying a permission error forever.
                _settle([], [], [(entry_id, attempts) for entry_id, attempts, _ in entries])
                stats["dropped"] += len(entries)
                if exc.code == 403:
                    TeamCloudPolicy.get(force=True)
                continue
            TeamCache._trip_cooldown(cloud_url, "put")
            _settle([], [(entry_id, attempts + 1) for entry_id, attempts, _ in entries], [])
            stats["retried"] += len(entries)
            return stats
        except Exception:
            TeamCache._trip_cooldown(cloud_url, "put")
            _settle([], [(entry_id, attempts + 1) for entry_id, attempts, _ in entries], [])
            stats["retried"] += len(entries)
            return stats

        TeamCache._clear_cooldown(cloud_url, "put")
        results = data.get("results") if isinstance(data, dict) else None
        by_index = {}
        if isinstance(results, list):
            for item in results:
                if isinstance(item, dict) and isinstance(item.get("index"), int):
                    by_index[item["index"]] = bool(item.get("success"))

        acks: List[int] = []
        retry: List[Tuple[int, int]] = []
        drop: List[Tuple[int, int]] = []
        by_error = {}
        if isinstance(results, list):
            for item in results:
                if isinstance(item, dict) and isinstance(item.get("index"), int):
                    by_error[item["index"]] = str(item.get("error") or "")
        for index, (entry_id, attempts, _payload) in enumerate(entries):
            if by_index.get(index, False):
                acks.append(entry_id)
                stats["acked"] += 1
                continue
            # A conflict is final: a newer signed entry already won, so
            # retrying the stale payload can never succeed.
            if by_error.get(index, "").startswith("conflict") or by_error.get(index, "") in (
                "team_cloud_disabled", "team_cloud_feature_disabled",
            ):
                drop.append((entry_id, attempts + 1))
                stats["dropped"] += 1
            elif attempts + 1 >= MAX_ATTEMPTS:
                drop.append((entry_id, attempts + 1))
                stats["dropped"] += 1
            else:
                retry.append((entry_id, attempts + 1))
                stats["retried"] += 1
        _settle(acks, retry, drop)


def disable_background() -> None:
    """Stops and joins the background flusher (tests and one-shot CLIs)."""
    global _disabled
    with _lock:
        _disabled = True
        _wake.set()
        thread = _flusher
    if thread is not None and thread.is_alive():
        # A flush already in flight includes a registration attempt and a 3 s
        # request timeout; wait it out so a test cannot race a live sender.
        thread.join(timeout=6.0)


def enable_background() -> None:
    global _disabled
    with _lock:
        _disabled = False


def ensure_flusher() -> None:
    """Starts the background flusher (idempotent) and wakes it."""
    global _flusher
    with _lock:
        if _disabled:
            return
        _wake.set()
        if _flusher is not None and _flusher.is_alive():
            return
        _flusher = threading.Thread(
            target=_run_flusher, name="tokensafe-team-outbox", daemon=True
        )
        _flusher.start()


def _run_flusher() -> None:
    while True:
        # Wake on a new put (so a single entry still ships promptly) or on the
        # periodic interval (so a retry fires even when nothing new arrives).
        _wake.wait(FLUSH_INTERVAL)
        _wake.clear()
        if _disabled:
            return
        time.sleep(DEBOUNCE)  # let a burst accumulate into one batch
        if _disabled:
            return
        try:
            flush()
        except Exception as _ts_exc:
            _ts_record_swallowed('team_outbox', _ts_exc)
        try:
            from tokensafe.team_cache import TeamCache
            TeamCache.report_metrics()
        except Exception as _ts_exc:
            _ts_record_swallowed('team_outbox', _ts_exc)
