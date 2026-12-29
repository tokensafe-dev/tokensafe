"""Cross-Agent Shared Working-Set Bus.

Local, workspace-scoped fact cache shared across concurrent sessions and
subagents (`<data_dir>/workset_<repo_key>.json`, bounded LRU, TTL 30m).
When a sibling/subagent reads a file already digested by another session at the
exact same SHA-256, returns a compact 100-200 token Shared Fact Digest instead
of re-reading 20k-50k tokens. Pure Python stdlib. Fail-open everywhere.
Kill switch: `TOKENSAFE_SHARED_WORKSET=0`.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import weakref
from typing import Any, Dict, List, Optional


class _WeakLock:
    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()

    def __enter__(self) -> threading.Lock:
        self.lock.acquire()
        return self.lock

    def __exit__(self, *exc: Any) -> None:
        self.lock.release()


_WS_LOCKS_GUARD = threading.Lock()
_WS_LOCKS: "weakref.WeakValueDictionary[str, _WeakLock]" = weakref.WeakValueDictionary()


def _safe_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _ws_lock_for(path: str) -> _WeakLock:
    with _WS_LOCKS_GUARD:
        lk = _WS_LOCKS.get(path)
        if lk is None:
            lk = _WeakLock()
            _WS_LOCKS[path] = lk
        return lk

from tokensafe.atomic_io import write_text_atomic
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.paths import resolve_data_dir

TTL_S = 1800.0
MAX_ENTRIES = 128
MAX_RANGES_PER_FILE = 8


def workset_enabled() -> bool:
    return os.environ.get("TOKENSAFE_SHARED_WORKSET", "1").strip().lower() not in ("0", "false", "no", "off")


def _repo_key(root: str) -> str:
    real = os.path.realpath(os.path.abspath(root or os.getcwd()))
    return hashlib.sha256(real.encode("utf-8", errors="replace")).hexdigest()[:16]


def _bus_path(root: str) -> str:
    return os.path.join(resolve_data_dir(), f"workset_{_repo_key(root)}.json")


def _load(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"files": {}}


def _as_float(val: Any) -> float:
    try:
        return float(val or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _prune(files: Dict[str, Any], now: float) -> Dict[str, Any]:
    live = {
        k: v for k, v in files.items()
        if isinstance(v, dict) and (now - _as_float(v.get("ts"))) < TTL_S
    }
    if len(live) > MAX_ENTRIES:
        ordered = sorted(live.items(), key=lambda kv: _as_float(kv[1].get("ts")), reverse=True)
        live = dict(ordered[:MAX_ENTRIES])
    return live


def _rel_key(abs_path: str, root: str) -> str:
    real_p = os.path.realpath(abs_path)
    real_r = os.path.realpath(root)
    try:
        return os.path.relpath(real_p, real_r).replace("\\", "/")
    except ValueError:
        return real_p.replace("\\", "/")


def file_sha256(abs_path: str, max_bytes: int = 1024 * 1024) -> str:
    try:
        if os.path.getsize(abs_path) > max_bytes:
            return ""
        h = hashlib.sha256()
        with open(abs_path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return ""


def publish_fact(
    root: str,
    abs_path: str,
    *,
    session_id: str,
    digest: str,
    sha: str = "",
    symbols: Optional[List[str]] = None,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
) -> bool:
    if not workset_enabled() or not root or not abs_path or not digest:
        return False
    cur_sha = sha or file_sha256(abs_path)
    if not cur_sha:
        return False
    rel = _rel_key(abs_path, root)
    bp = _bus_path(root)
    now = time.time()
    clean_digest = " ".join(str(digest).split())[:600]
    is_range = start_line is not None and end_line is not None
    try:
        from tokensafe.bounded_flock import lock_file, unlock_file
        os.makedirs(os.path.dirname(bp) or ".", exist_ok=True)
        with _ws_lock_for(bp), open(bp + ".lock", "a+b") as _lf:
            _lk = lock_file(_lf, 1.0)
            if not _lk:
                return False
            try:
                data = _load(bp)
                files = _prune(data["files"], now)
                existing = files.get(rel)
                if is_range:
                    sl = max(1, int(start_line))
                    el = max(sl, int(end_line))
                    if isinstance(existing, dict) and existing.get("sha") == cur_sha:
                        entry = dict(existing)
                    else:
                        entry = {
                            "sha": cur_sha,
                            "session_id": "",
                            "ts": now,
                            "digest": "",
                            "symbols": [],
                            "ranges": [],
                        }
                    entry["ts"] = now
                    ranges = [
                        r for r in (entry.get("ranges") or [])
                        if isinstance(r, dict)
                        and r.get("sha") == cur_sha
                        and (now - _as_float(r.get("ts"))) < TTL_S
                        and not (_safe_int(r.get("start")) == sl and _safe_int(r.get("end")) == el)
                    ]
                    ranges.append({
                        "start": sl,
                        "end": el,
                        "sha": cur_sha,
                        "session_id": str(session_id or ""),
                        "ts": now,
                        "digest": clean_digest[:450],
                    })
                    if len(ranges) > MAX_RANGES_PER_FILE:
                        ranges.sort(key=lambda r: _as_float(r.get("ts")), reverse=True)
                        ranges = ranges[:MAX_RANGES_PER_FILE]
                    entry["ranges"] = ranges
                    files[rel] = entry
                else:
                    prev_ranges = (
                        [
                            r for r in (existing.get("ranges") or [])
                            if isinstance(r, dict) and r.get("sha") == cur_sha and (now - _as_float(r.get("ts"))) < TTL_S
                        ]
                        if isinstance(existing, dict) and existing.get("sha") == cur_sha
                        else []
                    )
                    new_entry: Dict[str, Any] = {
                        "sha": cur_sha,
                        "session_id": str(session_id or ""),
                        "ts": now,
                        "digest": clean_digest,
                        "symbols": [str(s) for s in (symbols or [])[:12]],
                    }
                    if prev_ranges:
                        new_entry["ranges"] = prev_ranges[:MAX_RANGES_PER_FILE]
                    files[rel] = new_entry
                data["files"] = files
                write_text_atomic(bp, json.dumps(data, ensure_ascii=False), fsync=False)
                return True
            finally:
                unlock_file(_lf, _lk)
    except Exception as exc:
        _ts_record_swallowed("shared_workset", exc)
        return False


def lookup_sibling_fact(
    root: str,
    abs_path: str,
    *,
    session_id: str,
    sha: str = "",
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Return a sibling session's Fact Digest when file SHA matches, else None."""
    if not workset_enabled() or not root or not abs_path or not session_id:
        return None
    cur_sha = sha or file_sha256(abs_path)
    if not cur_sha:
        return None
    rel = _rel_key(abs_path, root)
    data = _load(_bus_path(root))
    entry = data.get("files", {}).get(rel)
    if not isinstance(entry, dict):
        return None
    now = time.time()
    if (now - _as_float(entry.get("ts"))) >= TTL_S:
        return None
    if entry.get("sha") != cur_sha:
        return None
    # Check whole-file sibling digest first.
    if entry.get("digest") and entry.get("session_id") and entry.get("session_id") != session_id:
        if start_line is None and end_line is None:
            return {
                "rel_path": rel,
                "sha": cur_sha,
                "symbols": entry.get("symbols") or [],
                "text": (
                    f"// [TokenSafe Shared Workset Hit: {rel} (sha:{cur_sha[:8]})]\n"
                    f"{entry.get('digest', '')}\n"
                    f"// Full read: smart_read_file(path='{rel}', force_full=true)"
                ),
            }
    # Check covering ranged sibling digest.
    if start_line is not None and end_line is not None:
        sl = max(1, int(start_line))
        el = max(sl, int(end_line))
        for r in entry.get("ranges") or []:
            if not isinstance(r, dict):
                continue
            if r.get("sha") != cur_sha or (now - _as_float(r.get("ts"))) >= TTL_S:
                continue
            r_sid = str(r.get("session_id") or "")
            if not r_sid or r_sid == session_id:
                continue
            r_sl = _safe_int(r.get("start"))
            r_el = _safe_int(r.get("end"))
            if r_sl > 0 and r_sl <= sl and r_el >= el and r.get("digest"):
                return {
                    "rel_path": rel,
                    "sha": cur_sha,
                    "start_line": r_sl,
                    "end_line": r_el,
                    "symbols": entry.get("symbols") or [],
                    "text": (
                        f"// [TokenSafe Shared Workset Hit: {rel}:{r_sl}-{r_el} (sha:{cur_sha[:8]})]\n"
                        f"{r.get('digest', '')}\n"
                        f"// Full slice: smart_read_file(path='{rel}', start_line={sl}, end_line={el}, force_full=true)"
                    ),
                }
        # Whole-file sibling digest also covers any slice if present.
        if entry.get("digest") and entry.get("session_id") and entry.get("session_id") != session_id:
            return {
                "rel_path": rel,
                "sha": cur_sha,
                "symbols": entry.get("symbols") or [],
                "text": (
                    f"// [TokenSafe Shared Workset Hit: {rel} (whole file, sha:{cur_sha[:8]})]\n"
                    f"{entry.get('digest', '')}\n"
                    f"// Full slice: smart_read_file(path='{rel}', start_line={sl}, end_line={el}, force_full=true)"
                ),
            }
    return None
