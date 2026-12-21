"""proxy.log emission: UTC timestamps, session context and durable writes.

launchd and systemd point proxy.log at the daemon's stdout/stderr. Python
block-buffers stdout when it is not a terminal, so `print()`ed pipeline events
sat in the buffer for minutes, vanished on restart, and left the file's mtime
stale — `tokensafe proxy status` then reported "the daemon is up but nothing
reaches it" for a proxy that was serving every request. Every `[TokenSafe]`
line goes through `proxy_log()`: UTC-timestamped, flushed to stderr (line
buffered even when redirected, and the same file under both service managers),
and never raising into a request.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import sys
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

_PROXY_LOG_LOCK = threading.Lock()

_SCRUB_SEEN_LOCK = threading.Lock()
_SCRUB_SEEN_MAX = 512
_SCRUB_SEEN: Dict[str, set] = {}


def proxy_log_utc_now() -> str:
    """ISO 8601 UTC stamp (second resolution) for every proxy.log line."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _context_suffix(context: Optional[Dict[str, Any]]) -> str:
    if not context:
        return ""
    parts: List[str] = []
    for key in ("session", "model", "provider", "upstream"):
        value = context.get(key)
        if value:
            parts.append(f"{key}={value}")
    return f" | {' '.join(parts)}" if parts else ""


def format_proxy_log(message: str, context: Optional[Dict[str, Any]] = None) -> str:
    """One complete proxy.log line: `[TokenSafe] <UTC> <message> | <context>`."""
    return f"[TokenSafe] {proxy_log_utc_now()} {message}{_context_suffix(context)}\n"


def proxy_log(message: str, context: Optional[Dict[str, Any]] = None) -> None:
    """Write a timestamped, flushed line to stderr; never raises."""
    line = format_proxy_log(message, context)
    try:
        stream = getattr(sys, "stderr", None)
        if stream is None:
            return
        with _PROXY_LOG_LOCK:
            stream.write(line)
            stream.flush()
    except Exception as _ts_exc:
        _ts_record_swallowed('proxy_pkg.logs', _ts_exc)


def enable_line_buffered_stdout() -> None:
    """Flush stdout on every newline when it is redirected to proxy.log.

    The daemon banners and any remaining print() call then reach the file
    immediately instead of at the next 8 KiB boundary.
    """
    stream = getattr(sys, "stdout", None)
    if stream is None:
        return
    try:
        stream.reconfigure(line_buffering=True)
    except Exception as _ts_exc:
        _ts_record_swallowed('proxy_pkg.logs', _ts_exc)


def scrub_log_should_emit(session_id: str, secret_types: List[str]) -> bool:
    """True the first time a session scrubs this set of secret types.

    A secret that sits in the conversation history is re-scrubbed on every
    request; logging each occurrence filled 28% of proxy.log with the same
    line. One line per (session, type set) is enough to see the leak once.
    """
    key = str(session_id or "anonymous")[:64]
    types = ",".join(secret_types or [])
    with _SCRUB_SEEN_LOCK:
        seen = _SCRUB_SEEN.get(key)
        if seen is None:
            if len(_SCRUB_SEEN) >= _SCRUB_SEEN_MAX:
                _SCRUB_SEEN.clear()
            seen = set()
            _SCRUB_SEEN[key] = seen
        if types in seen:
            return False
        seen.add(types)
        return True


def reset_scrub_log_seen() -> None:
    """Test seam: forget which sessions already logged a scrub."""
    with _SCRUB_SEEN_LOCK:
        _SCRUB_SEEN.clear()
