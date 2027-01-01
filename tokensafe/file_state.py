"""
TokenSafe File-State Tracker (stale-edit guard).

Records a content-hash snapshot of every file the model has just SEEN (Read)
or just REWRITTEN (Write/Edit) — machine-level state shared by all agents —
so PreToolUse hooks can detect externally-changed edit targets (build output,
linters/formatters, another concurrent session) BEFORE the edit lands.

Why: an edit against a stale file either corrupts content (hosts without
native protection) or fails and forces the model to re-read the whole file,
burning a full file-worth of context on every occurrence.

Design rules:
- Fail-open everywhere: any internal error returns None/False so the guard
  degrades to "no opinion" and never blocks a tool call by itself.
- ``ask``/``force_ask`` only, never deny (same philosophy as guard_write).
- Kill switch: TOKENSAFE_STALE_GUARD=0 disables the PreToolUse checks;
  tracking (PostToolUse hashing) stays harmless and keeps running.
- State lives in <data_dir>/file_state.json, atomic writes, LRU-capped.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import json
import time
import hashlib
import tempfile
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from tokensafe.atomic_io import write_text_atomic
from tokensafe.bounded_flock import lock_file, unlock_file
from tokensafe.paths import resolve_data_dir
from tokensafe.win_paths import state_key

STATE_FILENAME = "file_state.json"
_MAX_ENTRIES = 512
_MAX_FILE_BYTES = 1_000_000
_ENTRY_TTL_S = 7 * 86400

# Files that are never tracked: binaries, generated bundles, lockfiles and
# anything under TokenSafe's own data dir (self-edits would poison the map).
_SKIP_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".tar",
    ".gz", ".bz2", ".7z", ".rar", ".mp4", ".mov", ".mp3", ".wav", ".woff",
    ".woff2", ".ttf", ".otf", ".eot", ".db", ".sqlite", ".sqlite3", ".pyc",
    ".pyo", ".class", ".jar", ".so", ".dylib", ".node", ".wasm", ".exe",
    ".dll", ".bin", ".iso", ".dmg", ".min.js", ".min.css", ".map", ".lock",
)
_SKIP_PARTS = (
    ".git", "node_modules", "dist", "build", "out", "__pycache__",
    ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache", "vendor",
)


def guard_enabled() -> bool:
    """Kill switch for the PreToolUse stale checks (tracking is always safe)."""
    return os.environ.get("TOKENSAFE_STALE_GUARD", "").strip().lower() not in ("0", "false", "no")


def _state_path() -> str:
    return os.path.join(resolve_data_dir(), STATE_FILENAME)


def _skip_path(path: str) -> bool:
    try:
        real = os.path.realpath(path)
        data_root = os.path.realpath(resolve_data_dir())
        if real == data_root or real.startswith(data_root + os.sep):
            return True
        home = os.path.realpath(os.path.expanduser("~"))
        ts_home = os.path.join(home, ".tokensafe")
        if real == ts_home or real.startswith(ts_home + os.sep):
            return True
        lowered = real.lower()
        if lowered.endswith(_SKIP_SUFFIXES):
            return True
        parts = {p.lower() for p in os.path.normpath(real).split(os.sep)}
        if parts & set(_SKIP_PARTS):
            return True
        return os.path.getsize(real) > _MAX_FILE_BYTES
    except OSError:
        return True


def _load_state() -> Dict[str, Any]:
    try:
        with open(_state_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@contextmanager
def _state_lock(target_path: str):
    os.makedirs(os.path.dirname(target_path) or ".", exist_ok=True)
    fh = None
    kind = ""
    try:
        try:
            fh = open(target_path + ".lock", "a+b")
            kind = lock_file(fh, 1.0)
        except OSError:
            fh = None
            kind = ""
        yield bool(kind)
    finally:
        if fh is not None:
            if kind:
                unlock_file(fh, kind)
            try:
                fh.close()
            except OSError:
                pass


def _save_state(state: Dict[str, Any]) -> None:
    try:
        write_text_atomic(_state_path(), json.dumps(state))
    except Exception as _ts_exc:
        _ts_record_swallowed('file_state', _ts_exc)


def _prune_state(state: Dict[str, Any]) -> Dict[str, Any]:
    now = time.time()
    live = {
        k: v for k, v in state.items()
        if isinstance(v, dict) and (now - float(v.get("ts") or 0)) < _ENTRY_TTL_S
    }
    if len(live) > _MAX_ENTRIES:
        ranked = sorted(live.items(), key=lambda kv: float(kv[1].get("ts") or 0), reverse=True)
        live = dict(ranked[:_MAX_ENTRIES])
    return live


def path_keys(path: str) -> List[str]:
    """State keys for a path: the literal key plus its symlink-resolved alias.

    Hosts hand native tools one spelling (/var/... on macOS) and the MCP server
    the resolved one (/private/var/...). Recording and looking up both keeps a
    write from looking like an external edit on the other spelling; the literal
    key stays first so the documented no-symlink-walk stability is preserved
    for entries that were never aliased.
    """
    keys: List[str] = []
    candidates = [str(path)]
    try:
        candidates.append(os.path.realpath(os.path.abspath(os.path.expanduser(str(path)))))
    except Exception as _ts_exc:
        _ts_record_swallowed('file_state', _ts_exc)
    for candidate in candidates:
        key = state_key(candidate)
        if key and key not in keys:
            keys.append(key)
    return keys


def record_seen(path: str, ranges: Optional[List[Any]] = None) -> bool:
    """Snapshots the current on-disk hash of ``path`` (post-Read/post-Write).

    Optional ``ranges`` stores delivered ``(start_line, end_line)`` tuples so
    MCP ``apply_edits`` can recognize native ``read_file`` coverage when the
    file hash still matches. Returns True when a snapshot was recorded."""
    if not path:
        return False
    keys = path_keys(path)
    if not keys:
        return False
    abs_p = os.path.abspath(os.path.expanduser(path))
    try:
        if not os.path.exists(abs_p):
            raise FileNotFoundError(abs_p)
        if _skip_path(keys[0]):
            return False
        if os.path.getsize(abs_p) > _MAX_FILE_BYTES:
            return False
        with open(abs_p, "rb") as f:
            blob = f.read()
    except FileNotFoundError:
        try:
            with _state_lock(_state_path()):
                state = _prune_state(_load_state())
                if any(key in state for key in keys):
                    for key in keys:
                        state.pop(key, None)
                    _save_state(state)
        except Exception as _ts_exc:
            _ts_record_swallowed('file_state', _ts_exc)
        return False
    except Exception:
        return False
    try:
        sha = hashlib.sha256(blob).hexdigest()
        norm_ranges: List[List[int]] = []
        if ranges:
            for item in ranges:
                try:
                    lo, hi = int(item[0]), int(item[1])
                    if lo >= 1 and hi >= lo:
                        norm_ranges.append([lo, hi])
                except (TypeError, ValueError, IndexError):
                    continue
        entry: Dict[str, Any] = {"sha": sha, "ts": time.time(), "size": len(blob)}
        with _state_lock(_state_path()):
            state = _prune_state(_load_state())
            for key in keys:
                prev = state.get(key) if isinstance(state.get(key), dict) else None
                merged = list(norm_ranges)
                if prev and prev.get("sha") == sha and isinstance(prev.get("ranges"), list):
                    for r in prev["ranges"]:
                        if isinstance(r, list) and len(r) == 2 and r not in merged:
                            merged.append(r)
                cur_entry = dict(entry)
                if merged:
                    cur_entry["ranges"] = merged[-16:]
                state[key] = cur_entry
            # Trim AFTER insertion so the cap holds on the saved snapshot too.
            state = _prune_state(state)
            _save_state(state)
        return True
    except Exception:
        return False


def check_stale(path: str) -> Optional[Dict[str, Any]]:
    """Returns staleness info when ``path`` changed on disk since the last
    snapshot, else None (never seen, unchanged, deleted, or untrackable)."""
    if not path:
        return None
    try:
        keys = path_keys(path)
        if not keys or _skip_path(keys[0]):
            return None
        state = _load_state()
        entries = [state.get(key) for key in keys]
        entries = [item for item in entries if isinstance(item, dict)]
        if not entries:
            return None
        entry = max(entries, key=lambda item: float(item.get("ts") or 0))
        abs_p = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(abs_p) or os.path.getsize(abs_p) > _MAX_FILE_BYTES:
            return None
        with open(abs_p, "rb") as f:
            blob = f.read(_MAX_FILE_BYTES + 1)
        if len(blob) > _MAX_FILE_BYTES:
            return None
        sha = hashlib.sha256(blob).hexdigest()
        if sha == entry.get("sha"):
            return None
        return {
            "age_s": round(time.time() - float(entry.get("ts") or 0)),
            "size_seen": int(entry.get("size") or 0),
            "size_now": len(blob),
        }
    except Exception:
        return None


def seen_ranges(path: str) -> List[Any]:
    """Returns delivered ``(start_line, end_line)`` tuples recorded by native
    reads when ``path`` still matches the snapshotted SHA-256."""
    if not path:
        return []
    try:
        keys = path_keys(path)
        if not keys or _skip_path(keys[0]):
            return []
        state = _load_state()
        entries = [state.get(k) for k in keys if isinstance(state.get(k), dict)]
        if not entries:
            return []
        entry = max(entries, key=lambda item: float(item.get("ts") or 0))
        raw_ranges = entry.get("ranges")
        if not isinstance(raw_ranges, list) or not raw_ranges:
            return []
        with open(keys[0], "rb") as f:
            sha = hashlib.sha256(f.read()).hexdigest()
        if sha != entry.get("sha"):
            return []
        out = []
        for item in raw_ranges:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                lo, hi = int(item[0]), int(item[1])
                if lo >= 1 and hi >= lo:
                    out.append((lo, hi))
        return out
    except Exception:
        return []


def estimate_reread_tokens(path: str, cap: int = 50_000) -> int:
    """Cheap counterfactual for the wasted re-read mass (bytes/4 heuristic)."""
    try:
        return min(cap, os.path.getsize(os.path.abspath(path)) // 4)
    except Exception:
        return 0


class FileState:
    """Namespace facade so hook call sites read naturally
    (``FileState.record_seen(path)``) while the module-level functions above
    stay directly importable for tests."""

    guard_enabled = staticmethod(guard_enabled)
    record_seen = staticmethod(record_seen)
    seen_ranges = staticmethod(seen_ranges)
    check_stale = staticmethod(check_stale)
    estimate_reread_tokens = staticmethod(estimate_reread_tokens)


# --- Session-Scoped Delta / Diff-on-Re-Read (Layer 1, v5.25) ---
_DELTA_CACHE_NAME = "read_deltas.json"
_DELTA_MAX_ENTRIES = 128
_DELTA_TTL_S = 7200.0


def _delta_cache_enabled() -> bool:
    return os.environ.get("TOKENSAFE_DELTA_READ", "1").strip().lower() not in ("0", "false", "no", "off")


def _delta_cache_path() -> str:
    return os.path.join(resolve_data_dir(), _DELTA_CACHE_NAME)


def _load_deltas() -> Dict[str, Any]:
    try:
        with open(_delta_cache_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_deltas(state: Dict[str, Any]) -> None:
    now = time.time()
    alive = {
        k: v for k, v in state.items()
        if isinstance(v, dict) and (now - float(v.get("ts") or 0)) < _DELTA_TTL_S
    }
    if len(alive) > _DELTA_MAX_ENTRIES:
        ranked = sorted(alive.items(), key=lambda kv: float(kv[1].get("ts") or 0), reverse=True)
        alive = dict(ranked[:_DELTA_MAX_ENTRIES])
    try:
        from tokensafe.atomic_io import write_text_atomic
        path = _delta_cache_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_text_atomic(path, json.dumps(alive, ensure_ascii=False))
    except OSError:
        pass


def _read_delta_key(session_id: str, abs_path: str, slice_key: str) -> str:
    raw = f"{session_id or 'default'}\x00{state_key(abs_path)}\x00{slice_key or '*'}"
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:24]


def record_read_slice(
    session_id: str,
    abs_path: str,
    slice_key: str,
    file_sha: str,
    slice_text: str,
    step_no: int = 0,
) -> None:
    """Remember a delivered slice for Delta / Diff-on-Re-Read (Layer 1)."""
    if not _delta_cache_enabled() or not abs_path or not slice_text or len(slice_text) > 120_000:
        return
    with _state_lock(_delta_cache_path()):
        state = _load_deltas()
        key = _read_delta_key(session_id, abs_path, slice_key)
        state[key] = {
            "session_id": str(session_id or "default"),
            "sha": str(file_sha or ""),
            "text": slice_text,
            "step": int(step_no or 0),
            "ts": time.time(),
        }
        _save_deltas(state)


def check_read_delta(
    session_id: str,
    abs_path: str,
    slice_key: str,
    current_file_sha: str,
    current_slice_text: str,
) -> Optional[str]:
    """Return compact UNMODIFIED marker or minimal unified diff on repeat reads.

    Returns None when no prior slice exists, cache is disabled, or the diff is
    >= 40% of the current slice size (honest pass-through).
    """
    if not _delta_cache_enabled() or not abs_path or len(current_slice_text or "") < 400:
        return None
    state = _load_deltas()
    key = _read_delta_key(session_id, abs_path, slice_key)
    entry = state.get(key)
    if not isinstance(entry, dict):
        return None
    if (time.time() - float(entry.get("ts") or 0)) >= _DELTA_TTL_S:
        return None
    prev_sha = str(entry.get("sha") or "")
    prev_text = str(entry.get("text") or "")
    prev_step = int(entry.get("step") or 0)
    step_note = f"step #{prev_step}" if prev_step > 0 else "earlier in this session"
    short_sha = (current_file_sha or "")[:12]

    if prev_sha and current_file_sha and prev_sha == current_file_sha and prev_text == current_slice_text:
        return f"// [TokenSafe Delta: UNMODIFIED since {step_note}, ver={short_sha} — pass force_full=true to re-emit]"

    if not prev_text or prev_text == current_slice_text:
        return None

    import difflib
    diff_lines = list(
        difflib.unified_diff(
            prev_text.splitlines(),
            current_slice_text.splitlines(),
            fromfile=f"prev:{os.path.basename(abs_path)}",
            tofile=f"curr:{os.path.basename(abs_path)}",
            n=2,
            lineterm="",
        )
    )
    if not diff_lines:
        return f"// [TokenSafe Delta: UNMODIFIED since {step_note}, ver={short_sha} — pass force_full=true to re-emit]"
    diff_text = "\n".join(diff_lines)
    if len(diff_text) >= len(current_slice_text) * 0.40:
        return None
    adds = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    dels = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    return f"// [TokenSafe Delta: modified (+{adds}/-{dels}) since {step_note}, ver={short_sha}]\n{diff_text}"


def clear_session_read_deltas(session_id: str) -> int:
    """Clear delta cache for a session (called on /compact or post-compaction recovery)."""
    with _state_lock(_delta_cache_path()):
        state = _load_deltas()
        sid = str(session_id or "default")
        keep = {k: v for k, v in state.items() if isinstance(v, dict) and v.get("session_id") != sid}
        removed = len(state) - len(keep)
        if removed:
            _save_deltas(keep)
    return removed
