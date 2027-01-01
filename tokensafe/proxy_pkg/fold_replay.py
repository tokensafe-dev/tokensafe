"""Folds the proxy made once are sent again on every later turn.

The client resends its full history, so a tool result folded on turn N arrives
unfolded on turn N+1. Sending it unfolded changes the history the provider has
cached: the whole conversation is billed again at the write price, and the fold
saved nothing. Each folded message is therefore remembered under the digest of
the message the client sends, and put back before the folding stages run.

One small file per session under `<data>/fold_replay` keeps this true after a
proxy restart.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, List

from tokensafe.atomic_io import write_text_atomic
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.paths import resolve_data_dir

DIRNAME = "fold_replay"
MAX_SESSIONS = 64
MAX_AGE_S = 7 * 86400.0
MAX_MESSAGE_CHARS = 1024 * 1024  # a larger replacement stays in memory only

_LOCK = threading.Lock()
_SESSIONS: "OrderedDict[str, Dict[str, Dict[str, Any]]]" = OrderedDict()


def reset_fold_replay() -> None:
    """Forget the in-memory sessions (tests, and a simulated restart)."""
    with _LOCK:
        _SESSIONS.clear()


def _path(scope: str) -> str:
    name = hashlib.sha256(scope.encode("utf-8", "replace")).hexdigest()[:24]
    return os.path.join(resolve_data_dir(), DIRNAME, f"{name}.json")


def _session_locked(scope: str) -> Dict[str, Dict[str, Any]]:
    path = _path(scope)
    entries = _SESSIONS.get(path)
    if entries is None:
        entries = {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                entries = {k: v for k, v in raw.items() if isinstance(v, dict) and v.get("role")}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            _ts_record_swallowed("proxy_pkg.fold_replay", exc)
        _SESSIONS[path] = entries
        while len(_SESSIONS) > MAX_SESSIONS:
            _SESSIONS.popitem(last=False)
    _SESSIONS.move_to_end(path)
    return entries


def _save_locked(scope: str, entries: Dict[str, Dict[str, Any]]) -> None:
    path = _path(scope)
    directory = os.path.dirname(path)
    try:
        new_session = not os.path.exists(path)
        os.makedirs(directory, exist_ok=True)
        small = {k: v for k, v in entries.items() if len(json.dumps(v, ensure_ascii=False)) <= MAX_MESSAGE_CHARS}
        write_text_atomic(path, json.dumps(small, ensure_ascii=False), fsync=False)
        if new_session:
            limit = time.time() - MAX_AGE_S
            for name in os.listdir(directory):
                old = os.path.join(directory, name)
                if os.path.getmtime(old) < limit:
                    os.unlink(old)
    except OSError as exc:
        _ts_record_swallowed("proxy_pkg.fold_replay", exc)


def _without_cache_control(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_cache_control(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_without_cache_control(v) for v in value]
    return value


def _digest(msg: Any) -> str:
    """Identity of a message that a fold can touch; "" for the others."""
    if not isinstance(msg, dict):
        return ""
    role = msg.get("role")
    foldable = (
        role == "tool"
        or (role == "user" and isinstance(msg.get("content"), list))
        or (role == "assistant" and bool(msg.get("_tokensafe_thinking")))
    )
    if not foldable:
        return ""
    # Clients move `cache_control` between turns.
    raw = json.dumps(_without_cache_control(msg), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:32]


def fold_keys(messages: List[Any]) -> List[str]:
    """One key per message, "" where nothing can be folded.

    The occurrence is part of the key: an image the user attaches again is a
    new message, not the folded one."""
    seen: Counter = Counter()
    keys: List[str] = []
    for msg in messages:
        digest = _digest(msg)
        if digest:
            keys.append(f"{digest}:{seen[digest]}")
            seen[digest] += 1
        else:
            keys.append("")
    return keys


def replay_folds(messages: List[Any], keys: List[str], scope: str) -> List[Any]:
    """`messages` with every earlier fold of this session put back."""
    with _LOCK:
        entries = _session_locked(scope)
        if not entries:
            return messages
        return [
            json.loads(json.dumps(entries[key])) if key and key in entries else msg
            for msg, key in zip(messages, keys)
        ]


def remember_folds(
    before: List[Any], after: List[Any], keys: List[str], scope: str
) -> int:
    """Stores what the folding stages changed and returns how many messages it was.

    `before` is the list as `replay_folds` returned it, `keys` come from the
    client's own messages."""
    if not (len(before) == len(after) == len(keys)):
        return 0
    changed = [i for i, key in enumerate(keys) if key and _digest(before[i]) != _digest(after[i])]
    if not changed:
        return 0
    with _LOCK:
        entries = _session_locked(scope)
        for i in changed:
            entries[keys[i]] = json.loads(json.dumps(after[i]))
        _save_locked(scope, entries)
    return len(changed)
