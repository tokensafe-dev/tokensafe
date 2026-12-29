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
from typing import Any, Dict, List, Optional

_WS_LOCK = threading.Lock()

from tokensafe.atomic_io import write_text_atomic
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.paths import resolve_data_dir

TTL_S = 1800.0
MAX_ENTRIES = 128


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
) -> bool:
    if not workset_enabled() or not root or not abs_path or not digest:
        return False
    cur_sha = sha or file_sha256(abs_path)
    if not cur_sha:
        return False
    rel = _rel_key(abs_path, root)
    bp = _bus_path(root)
    now = time.time()
    try:
        from tokensafe.bounded_flock import lock_file, unlock_file
        os.makedirs(os.path.dirname(bp) or ".", exist_ok=True)
        with _WS_LOCK, open(bp + ".lock", "a+b") as _lf:
            _lk = lock_file(_lf, 1.0)
            if not _lk:
                return False
            try:
                data = _load(bp)
                files = _prune(data["files"], now)
                files[rel] = {
                    "sha": cur_sha,
                    "session_id": str(session_id or ""),
                    "ts": now,
                    "digest": " ".join(str(digest).split())[:600],
                    "symbols": [str(s) for s in (symbols or [])[:12]],
                }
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
) -> Optional[Dict[str, Any]]:
    """Return a sibling session's Fact Digest when file SHA matches, else None."""
    if not workset_enabled() or not root or not abs_path:
        return None
    cur_sha = sha or file_sha256(abs_path)
    if not cur_sha:
        return None
    rel = _rel_key(abs_path, root)
    data = _load(_bus_path(root))
    entry = data.get("files", {}).get(rel)
    if not isinstance(entry, dict):
        return None
    if (time.time() - _as_float(entry.get("ts"))) >= TTL_S:
        return None
    if entry.get("sha") != cur_sha:
        return None
    # Require explicit non-empty session_id so empty callers never self-hit.
    if not session_id or entry.get("session_id") == session_id:
        return None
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
