"""OUMV read advisory for a proxied session (proxy-stage).

The proxy is the only stage that sees what the host's read tool actually
returned, so it is the only one that can tell an agent, after the fact, that
the file it just paid for belongs to a stack OUMV can answer without reading
it again. It informs and never executes OUMV, so no request can fail on it.

Two rules keep it cheap:

* Only the *last* tool result is touched. Appending at the tail leaves every
  earlier byte of the prompt identical, so the KV-cache prefix survives.
* One advisory per session per workspace, like the PreToolUse hooks. The
  marker also makes a re-run idempotent when a client retries a request.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

ADVISORY_MARKER = "[TokenSafe OUMV]:"

# Below this the read was not expensive enough to be worth interrupting: an
# advisory on a 200-line file costs more attention than the file did.
MIN_RESULT_CHARS = 5000

# Reads that already return a skeleton or a ranked slice. Nudging them would
# tell an agent to replace OUMV-aware tooling with OUMV.
_SKIP_TOOLS = frozenset({"smart_read_file", "scoped_search", "repo_map", "get_architecture_graph", "get_api_surface"})

_SEEN: Dict[str, float] = {}
_SEEN_LOCK = threading.Lock()
_SEEN_TTL_S = 6 * 3600.0
_SEEN_MAX = 512


def _enabled() -> bool:
    """Default-on, opt-out in the FileState style: TOKENSAFE_PROXY_OUMV_NUDGE=0."""
    return os.environ.get("TOKENSAFE_PROXY_OUMV_NUDGE", "").strip().lower() not in ("0", "false", "no", "off")


def _claim(session_id: str, workspace_dir: str) -> bool:
    """True the first time this session asks about this workspace, then False.

    An in-memory claim, not a file marker: the hooks own the on-disk markers,
    and a proxy process is the only reader of its own dict."""
    key = f"{session_id or 'default'}:{workspace_dir}"
    now = time.time()
    with _SEEN_LOCK:
        if len(_SEEN) >= _SEEN_MAX:
            for stale in [k for k, ts in _SEEN.items() if now - ts > _SEEN_TTL_S]:
                _SEEN.pop(stale, None)
            if len(_SEEN) >= _SEEN_MAX:
                _SEEN.clear()
        stamp = _SEEN.get(key)
        if stamp is not None and (now - stamp) < _SEEN_TTL_S:
            return False
        _SEEN[key] = now
    return True


def reset_seen() -> None:
    """Test hook: forget which sessions were already advised."""
    with _SEEN_LOCK:
        _SEEN.clear()


def _call_meta(messages: List[Dict[str, Any]], call_id: str) -> Tuple[str, Dict[str, Any]]:
    """Tool name and arguments for `call_id`, newest assistant turn first.

    Hosts that omit tool ids (or reuse one) fall back to the most recent call
    the assistant made, which is what the trailing result belongs to."""
    from tokensafe.result_ledger import _assistant_tool_calls

    fallback: Tuple[str, Dict[str, Any]] = ("", {})
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for cid, name, args in _assistant_tool_calls(msg):
            if call_id and cid == call_id:
                return name, args
            if not fallback[0]:
                fallback = (name, args)
    return fallback


def _append_text(msg: Dict[str, Any], suffix: str) -> None:
    """Appends to the message's last text block, keeping the other blocks.

    `_set_result_text` collapses a block list to one block, which is right for
    a fold that replaces the content and wrong for a suffix that adds to it."""
    content = msg.get("content")
    if isinstance(content, list):
        for index in range(len(content) - 1, -1, -1):
            block = content[index]
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                content[index] = dict(block, text=block["text"] + suffix)
                return
        content.append({"type": "text", "text": suffix})
        return
    msg["content"] = ("" if content is None else str(content)) + suffix


def _advisory(pkg: Dict[str, Any], file_path: str, live_ports: List[int], chars: int) -> str:
    provider = str(pkg.get("provider") or "supported")
    framework = str(pkg.get("framework") or provider)
    base = os.path.basename(file_path or "this file")
    if live_ports:
        return (
            f"{ADVISORY_MARKER} a live {provider}/{framework} OUMV runtime is answering on port "
            f"{live_ports[0]}. Use the oumv tool (action='observe' | 'understand') for live "
            f"DOM/state/causality instead of reading '{base}' again."
        )
    return (
        f"{ADVISORY_MARKER} that result was {chars:,} chars of a {provider}/{framework} file. "
        f"oumv(action='brief', path='{base}') returns its skeleton and call sites, "
        f"oumv(action='understand', query='impact', target='{base}') returns who depends on it — "
        f"both statically, offline."
    )


def append_read_advisory(
    messages: List[Dict[str, Any]],
    session_id: str = "",
    workspace_dir: str = "",
    record_metrics: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Appends one OUMV advisory to the trailing tool result when it applies.

    Returns (messages, stats) and mutates `messages` in place: the caller
    already owns this request's copy.
    """
    stats: Dict[str, Any] = {"nudged": 0, "skipped": ""}
    if not messages or not _enabled():
        return messages, stats
    last = messages[-1]
    if not isinstance(last, dict) or str(last.get("role") or "") != "tool":
        stats["skipped"] = "not a tool result"
        return messages, stats

    from tokensafe.result_ledger import _result_text

    text = _result_text(last.get("content"))
    if not text:
        stats["skipped"] = "empty result"
        return messages, stats
    if ADVISORY_MARKER in text:
        stats["skipped"] = "already advised"
        return messages, stats
    if len(text) < MIN_RESULT_CHARS:
        stats["skipped"] = "result too small"
        return messages, stats

    name, args = _call_meta(messages, str(last.get("tool_call_id") or ""))
    if name in _SKIP_TOOLS:
        stats["skipped"] = "tool is already OUMV-aware"
        return messages, stats

    from tokensafe.history_compactor import _PATH_KEYS, _READ_TOOLS, _arg_value

    # Fail closed on an unidentified call: a host that omitted tool names can
    # only be matched to the most recent assistant call, and nudging about a
    # file that call did not read is worse than saying nothing.
    if not name or name not in _READ_TOOLS:
        stats["skipped"] = "not a read tool"
        return messages, stats
    file_path = _arg_value(args, _PATH_KEYS)
    if not file_path:
        stats["skipped"] = "no path in the call"
        return messages, stats

    from tokensafe.paths import get_active_workspace
    from tokensafe.retrofit import is_path_in_supported_oumv_scope

    ws = workspace_dir or get_active_workspace()
    if not ws:
        stats["skipped"] = "no workspace"
        return messages, stats
    pkg = is_path_in_supported_oumv_scope(ws, file_path, use_cache=True)
    if not pkg:
        stats["skipped"] = "stack has no OUMV adapter"
        return messages, stats

    from tokensafe.oumv_gateway import OUMVGateway

    if OUMVGateway.was_recently_used(ws):
        stats["skipped"] = "OUMV already used in this workspace"
        return messages, stats
    if not _claim(session_id, os.path.realpath(ws)):
        stats["skipped"] = "already advised in this session"
        return messages, stats

    try:
        live_ports = OUMVGateway.get_live_ports(ws)
    except Exception:
        live_ports = []
    note = _advisory(pkg, file_path, live_ports, len(text))
    _append_text(last, f"\n\n{note}")
    stats["nudged"] = 1
    stats["provider"] = str(pkg.get("provider") or "")
    stats["framework"] = str(pkg.get("framework") or "")
    if record_metrics:
        try:
            from tokensafe.metrics import MetricsTracker

            MetricsTracker().record_event(
                session_id=session_id or "proxy_session",
                event_type="OUMV_NUDGE",
                original_tokens=0,
                optimized_tokens=0,
                details={
                    "source": "proxy",
                    "file": file_path,
                    "provider": stats["provider"],
                    "framework": stats["framework"],
                    "live": bool(live_ports),
                },
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('proxy_oumv_nudge', _ts_exc)
    return messages, stats
