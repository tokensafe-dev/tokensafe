"""Lightweight, bounded telemetry for swallowed exceptions across TokenSafe subsystems.

Replaces invisible ``except Exception: pass`` black holes in high-signal
paths (OUMV gateway, dev supervisor, build parsers, review gate, edit verify)
with a cheap in-memory counter + bounded ring buffer surfaced by
``tokensafe doctor`` and ``tokensafe oumv doctor``.
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional

_MAX_RECENT = 64
_FLUSH_INTERVAL_SEC = 5.0
_LOCK = threading.Lock()
_COUNTS: Dict[str, int] = {}
_RECENT: Deque[Dict[str, Any]] = deque(maxlen=_MAX_RECENT)
_LAST_FLUSH = 0.0
_DIRTY = False


def _snapshot_path() -> str:
    try:
        from tokensafe.paths import resolve_data_dir
        base = resolve_data_dir()
    except Exception:
        base = os.path.join(os.path.expanduser("~"), ".tokensafe", "data")
    return os.path.join(base, "swallowed_errors.json")


def _persist_locked(force: bool = False) -> None:
    global _LAST_FLUSH, _DIRTY
    now = time.time()
    if not force and (now - _LAST_FLUSH) < _FLUSH_INTERVAL_SEC:
        return
    if not _COUNTS or (not force and not _DIRTY):
        return
    _LAST_FLUSH = now
    _DIRTY = False
    tmp = ""
    try:
        path = _snapshot_path()
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        merged_counts: Dict[str, int] = dict(_COUNTS)
        merged_recent: List[Dict[str, Any]] = list(_RECENT)[-20:]
        lock_path = path + ".lock"
        from contextlib import ExitStack
        with ExitStack() as stack:
            try:
                from tokensafe.bounded_flock import lock_file, unlock_file
                lf = stack.enter_context(open(lock_path, "a+", encoding="utf-8"))
                kind = lock_file(lf, 0.5)
                if kind:
                    stack.callback(unlock_file, lf, kind)
            except Exception:
                pass
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        existing = json.load(fh)
                    if isinstance(existing, dict):
                        for k, v in (existing.get("counts") or {}).items():
                            sk = str(k)
                            merged_counts[sk] = max(int(v or 0), merged_counts.get(sk, 0))
                        ex_recent = [r for r in (existing.get("recent") or []) if isinstance(r, dict)]
                        if ex_recent:
                            seen = {(r.get("ts"), r.get("subsystem"), r.get("error"), r.get("message")) for r in merged_recent}
                            for r in ex_recent:
                                rk = (r.get("ts"), r.get("subsystem"), r.get("error"), r.get("message"))
                                if rk not in seen:
                                    merged_recent.append(r)
                                    seen.add(rk)
                            merged_recent = sorted(merged_recent, key=lambda r: str(r.get("ts") or ""))[-20:]
                except (OSError, ValueError, TypeError):
                    pass
            payload = {
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "counts": merged_counts,
                "recent": merged_recent,
            }
            tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            os.replace(tmp, path)
            tmp = ""
    except OSError:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def record_swallowed(
    subsystem: str,
    exc: BaseException,
    context: str = "",
    *,
    persist: bool = False,
) -> None:
    """Record a caught exception that would otherwise be silently ignored."""
    global _DIRTY
    sub = str(subsystem or "unknown").strip()[:64] or "unknown"
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "subsystem": sub,
        "error": type(exc).__name__,
        "message": str(exc)[:200],
        "context": str(context or "")[:160],
    }
    with _LOCK:
        _COUNTS[sub] = _COUNTS.get(sub, 0) + 1
        _RECENT.append(entry)
        _DIRTY = True
        if persist:
            _persist_locked(force=False)


def get_summary(*, include_disk: bool = True, limit: int = 10) -> Dict[str, Any]:
    """Return aggregated swallowed error counts and the latest samples."""
    with _LOCK:
        counts = dict(_COUNTS)
        recent: List[Dict[str, Any]] = list(_RECENT)[-limit:]
    if include_disk:
        try:
            path = _snapshot_path()
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    raw_counts = data.get("counts")
                    if isinstance(raw_counts, dict):
                        for k, v in raw_counts.items():
                            iv = int(v or 0)
                            if iv > 0:
                                sk = str(k)
                                counts[sk] = max(counts.get(sk, 0), iv)
                    raw_recent = data.get("recent")
                    if isinstance(raw_recent, list) and not recent:
                        recent = [r for r in raw_recent if isinstance(r, dict)][-limit:]
        except Exception:
            pass
    return {
        "total": sum(counts.values()),
        "counts": dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "recent": recent,
    }


def _atexit_flush() -> None:
    if os.environ.get("TOKENSAFE_TESTS") == "1":
        return
    with _LOCK:
        if _DIRTY and _COUNTS:
            _persist_locked(force=True)


atexit.register(_atexit_flush)


def flush() -> None:
    """Flush in-memory snapshot to disk (best-effort)."""
    with _LOCK:
        _persist_locked(force=True)


def reset(*, clear_disk: bool = False) -> None:
    """Clear in-memory counters (primarily for tests)."""
    global _LAST_FLUSH
    with _LOCK:
        _COUNTS.clear()
        _RECENT.clear()
        _LAST_FLUSH = 0.0
    if clear_disk:
        try:
            path = _snapshot_path()
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass
