"""Deterministic KV-cache-safe replay cache for what the proxy changes in a request.

Stores opt-in ``proxy_ingress`` rewrites, the notes of ``sticky_notes`` and the
pinned system block by sha256 key, so subsequent turns (and tool-loop
continuations) resend byte-identical messages instead of reverting to the
client's copy and breaking the upstream prompt cache prefix.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from tokensafe.atomic_io import write_text_atomic
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.injection_frame import (
    extract_user_text,
    has_synthetic_frames,
    replace_user_text,
)
from tokensafe.paths import resolve_data_dir

CACHE_FILENAME = "prompt_replay_cache.json"
CACHE_MAX_ENTRIES = 512
CACHE_TTL_S = 24 * 3600.0

_LOCK = threading.Lock()
_CACHE: "OrderedDict[str, Tuple[float, str]]" = OrderedDict()
_LOADED_DIR: Optional[str] = None
_LAST_PERSIST_TS = 0.0
_DIRTY = False


def _should_persist() -> bool:
    """Skip disk persistence during isolated test runs without TOKENSAFE_DATA_DIR."""
    if os.environ.get("TOKENSAFE_TESTS") == "1" and not os.environ.get("TOKENSAFE_DATA_DIR"):
        return False
    return True


def _cache_key(user_only: str, scope: str = "") -> str:
    """Return the deterministic SHA-256 key for raw user prompt text."""
    material = f"{scope}\x00{user_only}" if scope else user_only
    return hashlib.sha256(material.encode("utf-8", errors="replace")).hexdigest()


def _load_locked() -> None:
    """Lazy-load persisted cache entries for the active data directory."""
    global _LOADED_DIR
    if not _should_persist():
        return
    data_dir = resolve_data_dir()
    if _LOADED_DIR == data_dir:
        return
    _LOADED_DIR = data_dir
    _CACHE.clear()
    path = os.path.join(data_dir, CACHE_FILENAME)
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            return
        now = time.time()
        for key, item in entries.items():
            if isinstance(key, str) and isinstance(item, list) and len(item) == 2 and isinstance(item[1], str):
                ts = float(item[0] or 0.0)
                if now - ts <= CACHE_TTL_S:
                    _CACHE[key] = (ts, item[1])
        while len(_CACHE) > CACHE_MAX_ENTRIES:
            _CACHE.popitem(last=False)
    except Exception as exc:
        _ts_record_swallowed("proxy_pkg.prompt_replay", exc)


def _persist_locked(force: bool = False) -> None:
    """Throttled atomic write of replay cache entries to disk."""
    global _LAST_PERSIST_TS, _DIRTY
    if not _should_persist():
        return
    now = time.time()
    if not force and (now - _LAST_PERSIST_TS) < 2.0:
        _DIRTY = True
        return
    _LAST_PERSIST_TS = now
    try:
        data_dir = resolve_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        path = os.path.join(data_dir, CACHE_FILENAME)
        payload = {"entries": {k: [ts, val] for k, (ts, val) in _CACHE.items()}}
        write_text_atomic(path, json.dumps(payload, ensure_ascii=False))
        _DIRTY = False
    except Exception as exc:
        _ts_record_swallowed("proxy_pkg.prompt_replay", exc)


def _flush_dirty_cache() -> None:
    with _LOCK:
        if _DIRTY and _should_persist():
            _persist_locked(force=True)


atexit.register(_flush_dirty_cache)


def reset_prompt_replay_cache() -> None:
    """Clear in-memory prompt replay state (primarily for tests)."""
    global _LOADED_DIR, _LAST_PERSIST_TS, _DIRTY
    with _LOCK:
        _CACHE.clear()
        _LOADED_DIR = None
        _LAST_PERSIST_TS = 0.0
        _DIRTY = False


def get_cached_prompt_replacement(user_only: str, scope: str = "") -> Optional[str]:
    """Return the previously emitted replacement for ``user_only``, or None on miss."""
    if not user_only or not user_only.strip():
        return None
    key = _cache_key(user_only, scope=scope)
    now = time.time()
    with _LOCK:
        _load_locked()
        entry = _CACHE.get(key)
        if entry is None:
            return None
        ts, val = entry
        if now - ts > CACHE_TTL_S:
            _CACHE.pop(key, None)
            return None
        _CACHE.move_to_end(key)
        return val


def put_cached_prompt_replacement(user_only: str, replacement: str, scope: str = "") -> None:
    """Record a deterministic replacement for ``user_only`` in the bounded LRU cache."""
    if not user_only or not user_only.strip() or not replacement:
        return
    key = _cache_key(user_only, scope=scope)
    now = time.time()
    with _LOCK:
        _load_locked()
        _CACHE[key] = (now, replacement)
        _CACHE.move_to_end(key)
        while len(_CACHE) > CACHE_MAX_ENTRIES:
            _CACHE.popitem(last=False)
        _persist_locked()


def replay_historical_user_prompts(
    messages: List[Dict[str, Any]],
    unwrap_fn: Callable[[Dict[str, Any]], Tuple[str, Any]],
    scope: str = "",
) -> int:
    """Replay cached prompt rewrites on ``messages[:-1]`` without mutating cache misses."""
    if not messages or len(messages) < 2:
        return 0
    replayed = 0
    for msg in messages[:-1]:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        raw_prompt, set_prompt = unwrap_fn(msg)
        if set_prompt is None or not raw_prompt:
            continue
        has_frames = has_synthetic_frames(raw_prompt)
        user_only = extract_user_text(raw_prompt) if has_frames else raw_prompt
        cached = get_cached_prompt_replacement(user_only, scope=scope)
        if cached is None or cached == user_only:
            continue
        if has_frames and has_synthetic_frames(cached):
            cached = extract_user_text(cached)
        updated = replace_user_text(raw_prompt, cached) if has_frames else cached
        set_prompt(updated)
        replayed += 1
    return replayed
