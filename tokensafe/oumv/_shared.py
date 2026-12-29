"""Shared constants, in-flight request tracking, and facade patch helpers for OUMV."""

from __future__ import annotations

import atexit  # noqa: F401
import difflib  # noqa: F401
import functools
import hashlib  # noqa: F401
import http.client  # noqa: F401
import inspect
import ipaddress  # noqa: F401
import itertools
import json  # noqa: F401
import os  # noqa: F401
import re  # noqa: F401
import socket  # noqa: F401
import sys
import threading
import time
import urllib.error  # noqa: F401
import urllib.parse  # noqa: F401
import urllib.request  # noqa: F401
import uuid
from collections import deque  # noqa: F401
from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: F401
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple  # noqa: F401

from tokensafe import oumv_home  # noqa: F401
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed  # noqa: F401
from tokensafe.file_kinds import contains_async_work_markers, is_background_job_path  # noqa: F401
from tokensafe.oumv_transport import (  # noqa: F401
    _ASYNC_SCOPE_NOTE,
    _CLIENT_MIN_VERSION,
    _CLIENT_PROTOCOL_VERSION,
    _DEFAULT_RPC_OPENER,
    _KEEP_ALIVE_POOL,
    _LOOPBACK_NAMES,
    _RPC_DEFAULT_TIMEOUT,
    _RPC_MAX_REPLY_BYTES,
    _RPC_MAX_TIMEOUT,
    _RPC_OPENER,
    _RPC_TIMEOUTS,
    _UNSUPPORTED_HINTS,
    _LOCALE_PATH_RE,
    OUMVRpcError,
    OUMVUnsupportedMethodError,
    _KeepAlivePool,
    _NoRedirect,
    _dedupe_fts_rows,
    _is_english_locale,
    _is_loopback_url,
    _is_low_signal_index_path,
    _is_method_missing,
    _remote_runtimes_allowed,
    _wire_at_least,
)
from tokensafe.paths import get_active_workspace, safe_getcwd  # noqa: F401
from tokensafe.win_paths import is_within  # noqa: F401

# Unique JSON-RPC ids per process: every call used to send id 1.
_RPC_IDS = itertools.count(1)

# Spec §2.1: every request carries a `requestId` the runtime can be asked to
# cancel. Handshake and cancel itself are control messages and carry none.
_NO_REQUEST_ID_METHODS = frozenset({"oumv/handshake", "oumv/cancel"})

# In-flight registry: {workspace key: {requestId: {"url", "method", "count", "startedAt"}}}
# in insertion order, so cancel(target='last') names the most recent request.
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: Dict[str, Dict[str, Dict[str, Any]]] = {}

# Per-thread call scope set by @_tracks_request: one tool call runs in one thread.
_CALL_CTX = threading.local()


def fget(name: str, default: Any) -> Any:
    """Resolve a module-level symbol via ``tokensafe.oumv_gateway`` so patches apply."""
    mod = sys.modules.get("tokensafe.oumv_gateway")
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return default


def get_active_workspace_via_facade() -> Optional[str]:
    """Return active workspace honoring patches on ``tokensafe.oumv_gateway``."""
    fn = fget("get_active_workspace", get_active_workspace)
    return fn()


def resolve_workspace(workspace_dir: Optional[str] = None) -> str:
    """Return a guaranteed non-empty workspace path."""
    return workspace_dir or get_active_workspace_via_facade() or safe_getcwd()


def current_rpc_opener() -> Any:
    """Return the active urllib opener honoring patches on ``tokensafe.oumv_gateway``."""
    return fget("_RPC_OPENER", _RPC_OPENER)


def _is_rpc_method_patched(cls: type, name: str) -> bool:
    """Return True when ``cls.<name>`` has been monkeypatched away from ``_OUMVRpcMixin``."""
    from tokensafe.oumv.rpc import _OUMVRpcMixin

    return inspect.getattr_static(cls, name) is not inspect.getattr_static(_OUMVRpcMixin, name)


def _new_request_id() -> str:
    """Return a fresh UUID4 request identifier."""
    return str(uuid.uuid4())


def _inflight_add(ws_key: str, request_id: str, url: str, method: str) -> None:
    """Register or bump an in-flight request id in insertion order."""
    with _INFLIGHT_LOCK:
        per_ws = _INFLIGHT.setdefault(ws_key, {})
        entry = per_ws.pop(request_id, None) or {"count": 0}
        entry.update({"url": url, "method": method, "startedAt": time.time()})
        entry["count"] += 1
        per_ws[request_id] = entry  # re-inserted last: most recent


def _inflight_remove(ws_key: str, request_id: str) -> None:
    """Decrement and drop an in-flight request id when its last RPC finishes."""
    with _INFLIGHT_LOCK:
        per_ws = _INFLIGHT.get(ws_key)
        if not per_ws or request_id not in per_ws:
            return
        per_ws[request_id]["count"] -= 1
        if per_ws[request_id]["count"] <= 0:
            del per_ws[request_id]
        if not per_ws:
            _INFLIGHT.pop(ws_key, None)


def _tracks_request(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Gives a public gateway call one requestId for all of its runtime RPCs.

    The caller may supply `request_id` (so a parallel call can cancel it);
    otherwise a uuid4 is generated. A result produced by a live runtime echoes
    it as `requestId`. Nested calls (preview's offline retry) reuse the outer
    scope.
    """

    @functools.wraps(fn)
    def wrapper(cls: Any, *args: Any, request_id: Optional[str] = None, **kwargs: Any) -> Any:
        outer = getattr(_CALL_CTX, "scope", None)
        rid = str(request_id or "").strip()
        if outer is not None and not rid:
            return fn(cls, *args, **kwargs)
        scope = {
            "requestId": rid or _new_request_id(),
            "ws": cls._ws_key(kwargs.get("workspace_dir")),
            "live": False,
        }
        _CALL_CTX.scope = scope
        try:
            res = fn(cls, *args, **kwargs)
        finally:
            _CALL_CTX.scope = outer
        if scope["live"] and isinstance(res, dict):
            res.setdefault("requestId", scope["requestId"])
        return res

    return wrapper
