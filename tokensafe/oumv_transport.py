"""OUMV RPC error types, redirect-blocking opener, keep-alive pool, and FTS row dedupe."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import atexit
import http.client
import ipaddress
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from typing import Any, Dict, List, Optional, Tuple


from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

_LOCALE_PATH_RE = re.compile(
    r"(^|/)(i18n|locales?|messages|translations|lang)(/|$)", re.IGNORECASE
)


def _is_low_signal_index_path(rel: str) -> bool:
    """Locale catalogs, generated code and docs/assets are not code hits."""
    path = str(rel or "").replace("\\", "/")
    if _LOCALE_PATH_RE.search(path):
        return True
    try:
        from tokensafe.graph_engine import _is_generated_file
        if _is_generated_file(path):
            return True
    except Exception as _ts_exc:
        _ts_record_swallowed("oumv_transport", _ts_exc)
    try:
        from tokensafe.file_kinds import is_doc_or_asset
        if is_doc_or_asset(path):
            return True
    except Exception as _ts_exc:
        _ts_record_swallowed("oumv_transport", _ts_exc)
    return False


def _is_english_locale(rel: str) -> bool:
    path = str(rel or "").replace("\\", "/").lower()
    return "/en/" in path or os.path.basename(path).startswith(("en.", "en-"))

def _dedupe_fts_rows(rows: List[Dict[str, Any]], per_file: int = 3) -> List[Dict[str, Any]]:
    """Group locale copies of one line and cap matches per file.

    A single `reviewGatekeeper` key exists in 12 `messages/<locale>/nav.ts`
    files. Returning all 12 teaches the caller nothing and pushes every real
    hit out of the limit; one representative (English when present) plus a
    `locales` count is the honest, useful answer.
    """
    buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    order: List[Tuple[str, str]] = []
    for row in rows or []:
        file = str(row.get("file") or "")
        if not file or _is_low_signal_index_path(file):
            continue
        content = re.sub(r"\s+", " ", str(row.get("content") or "")).strip()
        key = (os.path.basename(file).lower(), content)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(row)

    matches: List[Dict[str, Any]] = []
    per_file_counts: Dict[str, int] = {}
    for key in order:
        bucket = sorted(
            buckets[key],
            key=lambda row: (0 if _is_english_locale(str(row.get("file") or "")) else 1, str(row.get("file") or "")),
        )
        representative = bucket[0]
        file = str(representative.get("file") or "")
        if per_file_counts.get(file, 0) >= per_file:
            continue
        per_file_counts[file] = per_file_counts.get(file, 0) + 1
        entry = {
            "resourceId": f"text:{file}:{representative.get('line')}",
            "name": str(representative.get("content", ""))[:120],
            "kind": "text",
            "file": file,
            "lines": [int(representative.get("line") or 0), int(representative.get("line") or 0)],
            "signature": "",
            "refs": 0,
            "match": "fts-content",
        }
        if len(bucket) > 1:
            entry["locales"] = len(bucket)
        matches.append(entry)
    return matches
class OUMVRpcError(RuntimeError):
    """Raised when a live OUMV runtime explicitly returns a JSON-RPC error."""

    def __init__(
        self,
        message: str,
        code: Optional[int] = None,
        transport: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        # The JSON-RPC code, when the runtime sent one. Classification must not depend
        # on the message text: every adapter words -32601 differently.
        self.code = code
        # None: the runtime answered. "refused": nothing was delivered (safe to fall
        # back offline). "timeout": the request may have been applied — never retry
        # a write behind it.
        self.transport = transport
        self.data = data


class OUMVUnsupportedMethodError(OUMVRpcError):
    """The runtime answered but does not implement the requested method.

    This is not a safety rejection: the runtime cannot mediate the operation at
    all, so the gateway may perform the guarded offline edit instead.
    """


_UNSUPPORTED_HINTS = (
    "unknown method",
    "method not found",
    "-32601",
    "not implemented",
    "not supported",
)

# Handshake version this gateway speaks (previewEdit/batch/sandbox need 1.6.0).
_CLIENT_PROTOCOL_VERSION = "1.11.0"
_CLIENT_MIN_VERSION = "1.6.0"
_ASYNC_SCOPE_NOTE = "async/background job execution (queue worker not exercised)"


def _wire_at_least(version: str, floor: str) -> bool:
    """True when `version` is >= `floor` on MAJOR.MINOR.PATCH."""
    def _parts(value: str):
        try:
            return tuple(int(part) for part in str(value).split(".")[:3])
        except ValueError:
            return (0, 0, 0)
    return _parts(version) >= _parts(floor)

# Per-method HTTP budgets. A write that outlives its budget may still land in the
# runtime, so these are sized for real work, not for liveness probes.
_RPC_TIMEOUTS = {
    "oumv/handshake": 0.35,
    "oumv/applyEdit": 20.0,
    "oumv/previewEdit": 20.0,
    "oumv/verify": 25.0,
    "oumv/build": 25.0,
    "oumv/cancel": 5.0,
}
_RPC_DEFAULT_TIMEOUT = 10.0
_RPC_MAX_TIMEOUT = 175.0
_RPC_MAX_REPLY_BYTES = 16 * 1024 * 1024

_LOOPBACK_NAMES = frozenset({"localhost", "ip6-localhost", "ip6-loopback"})


def _is_loopback_url(url: Optional[str]) -> bool:
    """http(s) URL whose host is a loopback name or address."""
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in _LOOPBACK_NAMES or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _remote_runtimes_allowed() -> bool:
    return (os.environ.get("TOKENSAFE_OUMV_ALLOW_REMOTE") or "").strip().lower() in ("1", "true", "yes", "on")


def _is_method_missing(exc: BaseException) -> bool:
    """-32601 by code; message hints only when the runtime sent no code at all."""
    if not isinstance(exc, OUMVRpcError) or exc.transport:
        return False
    if exc.code is not None:
        return exc.code == -32601
    text = str(exc).lower()
    return any(hint in text for hint in _UNSUPPORTED_HINTS)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A runtime never redirects; following one would carry the session token
    and the edit payload to whatever host the Location header names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


# No proxies (HTTP_PROXY would otherwise route loopback traffic, token included,
# through a corporate proxy on Linux) and no redirects.
_RPC_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
_DEFAULT_RPC_OPENER = _RPC_OPENER


class _KeepAlivePool:
    """Bounded persistent HTTP/HTTPS connection pool for local OUMV RPC calls."""

    def __init__(self, max_per_host: int = 4, idle_ttl: float = 30.0):
        self._max_per_host = max_per_host
        self._idle_ttl = idle_ttl
        self._lock = threading.Lock()
        self._buckets: Dict[Tuple[str, str], deque] = {}

    def _new_conn(self, scheme: str, netloc: str, timeout: float) -> http.client.HTTPConnection:
        if scheme == "https":
            return http.client.HTTPSConnection(netloc, timeout=timeout)
        return http.client.HTTPConnection(netloc, timeout=timeout)

    def acquire(self, scheme: str, netloc: str, timeout: float) -> Tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        key = (scheme, netloc)
        with self._lock:
            q = self._buckets.get(key)
            while q:
                ts, conn = q.pop()
                if (now - ts) <= self._idle_ttl and conn.sock is not None:
                    conn.timeout = timeout
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        pass
                    return conn, True
                try:
                    conn.close()
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_transport', _ts_exc)
        return self._new_conn(scheme, netloc, timeout), False

    def release(self, scheme: str, netloc: str, conn: http.client.HTTPConnection) -> None:
        key = (scheme, netloc)
        now = time.monotonic()
        with self._lock:
            q = self._buckets.setdefault(key, deque())
            while len(q) >= self._max_per_host:
                _, evicted = q.popleft()
                try:
                    evicted.close()
                except Exception as _ts_exc:
                    _ts_record_swallowed('oumv_transport', _ts_exc)
            q.append((now, conn))

    def close_all(self) -> None:
        with self._lock:
            for q in self._buckets.values():
                while q:
                    _, conn = q.popleft()
                    try:
                        conn.close()
                    except Exception as _ts_exc:
                        _ts_record_swallowed('oumv_transport', _ts_exc)
            self._buckets.clear()


_KEEP_ALIVE_POOL = _KeepAlivePool()
atexit.register(_KEEP_ALIVE_POOL.close_all)


