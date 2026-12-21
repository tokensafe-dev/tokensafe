"""Delta screenshots: re-reading an edited image sends only the changed region (stage 2.2).

A screenshot read once and read again after a small UI edit used to cost a full
vision pass twice. The last delivered frame's tile signatures are kept per
``(session, real file, region)`` in ``data/image_delta.json`` (atomic write +
bounded flock, bounded size + TTL), and the raster behind them in
``data/cache/images/delta/<sha>.png``. On the next read the new frame is
compared tile-by-tile (64 px grid); when at least
``TOKENSAFE_DELTA_MIN_UNCHANGED`` (default 0.8) of the tiles are identical the
caller receives only the bounding box of the changed tiles.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import json
import os
import time
from typing import Any, Dict, Optional

from tokensafe.atomic_io import write_text_atomic
from tokensafe.bounded_flock import lock_file, unlock_file

STATE_FILENAME = "image_delta.json"
TTL_SECONDS = 12 * 3600
MAX_ENTRIES = 300
DEFAULT_MIN_UNCHANGED = 0.8
MIN_UNCHANGED_ENV = "TOKENSAFE_DELTA_MIN_UNCHANGED"


def min_unchanged() -> float:
    """Unchanged-tile ratio above which a delta is offered (0.5..0.999)."""
    raw = os.environ.get(MIN_UNCHANGED_ENV)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_MIN_UNCHANGED
    try:
        value = float(str(raw))
    except (TypeError, ValueError):
        return DEFAULT_MIN_UNCHANGED
    return max(0.5, min(0.999, value))


def state_path() -> str:
    from tokensafe.paths import resolve_data_dir

    return os.path.join(resolve_data_dir(), STATE_FILENAME)


def raster_dir() -> str:
    from tokensafe.paths import resolve_data_dir

    return os.path.join(resolve_data_dir(), "cache", "images", "delta")


def frame_key(session_id: str, real_path: str, region: str = "") -> str:
    """State key: one last frame per session, file and crop region."""
    return f"{session_id}|{os.path.realpath(real_path)}|{region}"


def _load(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
            return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def _prune(state: Dict[str, Any], now: float) -> Dict[str, Any]:
    fresh = {
        key: row for key, row in state.items()
        if isinstance(row, dict) and now - float(row.get("last_seen") or 0) <= TTL_SECONDS
    }
    if len(fresh) > MAX_ENTRIES:
        ordered = sorted(fresh.items(), key=lambda kv: float(kv[1].get("last_seen") or 0))
        fresh = dict(ordered[-MAX_ENTRIES:])
    return fresh


def get_frame(key: str) -> Optional[Dict[str, Any]]:
    """Last stored frame signature for a key, or None."""
    row = _load(state_path()).get(str(key or ""))
    if not isinstance(row, dict):
        return None
    if time.time() - float(row.get("last_seen") or 0) > TTL_SECONDS:
        return None
    return dict(row)


def _locked_update(key: str, row: Optional[Dict[str, Any]]) -> None:
    path = state_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lock_handle = None
    lock_kind = ""
    try:
        lock_handle = open(path + ".lock", "a+", encoding="utf-8")
        lock_kind = lock_file(lock_handle, 2.0)
    except Exception:
        lock_handle = None
    try:
        now = time.time()
        state = _prune(_load(path), now)
        if row is None:
            state.pop(str(key or ""), None)
        else:
            row = dict(row)
            row["last_seen"] = now
            state[str(key or "")] = row
        try:
            write_text_atomic(path, json.dumps(state), fsync=False)
        except Exception as _ts_exc:
            _ts_record_swallowed('image_delta', _ts_exc)
    finally:
        if lock_handle is not None:
            unlock_file(lock_handle, lock_kind)
            try:
                lock_handle.close()
            except Exception:
                pass


def _write_raster(blob: bytes, mime: str) -> str:
    """Persist the delivered raster next to the state (best effort)."""
    ext = ".png" if "png" in (mime or "").lower() else (".jpg" if "jpeg" in (mime or "").lower() else ".bin")
    digest = hashlib.sha1(blob).hexdigest()[:20]
    target_dir = raster_dir()
    path = os.path.join(target_dir, f"{digest}{ext}")
    try:
        if not os.path.exists(path):
            os.makedirs(target_dir, exist_ok=True)
            with open(path, "wb") as handle:
                handle.write(blob)
        return path
    except OSError:
        return ""


def remember_frame(
    key: str,
    blob: bytes,
    sigs: Optional[Dict[str, Any]],
    *,
    digest: str = "",
    mime: str = "image/png",
) -> Optional[str]:
    """Store the delivered frame's signatures and raster for the next read."""
    if not sigs:
        return None
    raster = _write_raster(blob, mime)
    row = {
        "width": sigs.get("width"),
        "height": sigs.get("height"),
        "tile": sigs.get("tile"),
        "cols": sigs.get("cols"),
        "rows": sigs.get("rows"),
        "sigs": sigs.get("sigs"),
        "digest": digest,
        "mime": mime,
        "raster": raster,
    }
    _locked_update(key, row)
    return raster


def forget_frame(key: str) -> None:
    """Drop a key's stored frame (used by tests and force_full resets)."""
    _locked_update(key, None)
