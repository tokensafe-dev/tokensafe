"""Per-call bridge between a host hook and the MCP server's conversation.

The stdio MCP process never learns the host's `conversationId`: the MCP
initialize request carries only `clientInfo.name`, and several windows of the
same host can share one server. The hooks do see the conversation id, so the
PreToolUse hook writes a short-lived marker for the tool call it is about to
allow; the MCP server reads the marker with the same tool + args before it
records an event. That binds savings to the conversation that made the call
without re-keying the `mcp:<client>` pointer/loop/telemetry state.

When no per-call marker exists, a prompt marker from PreInvocation is used only
if exactly one conversation is live for the workspace; otherwise the caller
gets an empty id and the footer says "turn boundary unknown" instead of using
another window's numbers.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import time
from typing import Any, Dict, Optional, Tuple

# The PreToolUse hook writes the marker, then the host may queue the MCP
# call behind a cold start or another request. The hook timeout is 10s, so a
# 5s marker expired before slow calls reached the server and silently degraded
# an exact binding to the prompt fallback. 30s covers the queue without
# widening the collision window much beyond one tool round trip.
_TOOL_TTL_SEC = 30.0
_PROMPT_TTL_SEC = 900.0
_MARKER_MAX_AGE_SEC = 3600.0

_TOOL_PREFIXES = (
    "mcp_tokensafe_tokensafe_",
    "mcp_tokensafe_",
    "mcp__tokensafe__",
    "tokensafe_",
)


def _data_dir() -> str:
    try:
        from tokensafe.paths import resolve_data_dir
        path = resolve_data_dir()
    except Exception:
        path = os.path.join(os.path.expanduser("~"), ".tokensafe", "data")
    try:
        os.makedirs(path, exist_ok=True)
    except Exception:
        pass
    return path


def tool_base(name: str) -> str:
    """Normalize a host tool name to the MCP tool name (`smart_read_file`)."""
    clean = str(name or "").strip()
    for prefix in _TOOL_PREFIXES:
        if clean.startswith(prefix):
            clean = clean[len(prefix):]
            break
    return clean


def args_digest(args: Any) -> str:
    try:
        payload = json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        payload = str(args)
    return hashlib.sha1(payload.encode("utf-8", "replace")).hexdigest()[:16]


def _write_marker(path: str, payload: Dict[str, Any]) -> None:
    try:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _read_marker(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _gc(data_dir: str, pattern: str, max_age: float) -> None:
    now = time.time()
    for path in glob.glob(os.path.join(data_dir, pattern)):
        try:
            if now - os.path.getmtime(path) > max_age:
                os.unlink(path)
        except OSError:
            pass


def record_tool_call(conversation_id: str, root: str, agent: str,
                     tool: str, args: Any) -> None:
    """Write the marker the MCP server reads for this exact tool call."""
    if not conversation_id:
        return
    data_dir = _data_dir()
    base = tool_base(tool)
    digest = args_digest(args)
    marker = {
        "conversation_id": str(conversation_id),
        "root": os.path.realpath(root) if root else "",
        "agent": str(agent or ""),
        "tool": str(tool or ""),
        "tool_base": base,
        "args_hash": digest,
        "ts": time.time(),
    }
    name = hashlib.sha1(f"{conversation_id}:{base}:{digest}".encode("utf-8")).hexdigest()[:16]
    _write_marker(os.path.join(data_dir, f"active_conv_{name}.json"), marker)
    _gc(data_dir, "active_conv_*.json", _MARKER_MAX_AGE_SEC)


def record_prompt(conversation_id: str, root: str, agent: str) -> None:
    """Write the single-live-conversation fallback marker."""
    if not conversation_id:
        return
    data_dir = _data_dir()
    name = hashlib.sha1(str(conversation_id).encode("utf-8")).hexdigest()[:16]
    _write_marker(os.path.join(data_dir, f"active_prompt_{name}.json"), {
        "conversation_id": str(conversation_id),
        "root": os.path.realpath(root) if root else "",
        "agent": str(agent or ""),
        "ts": time.time(),
    })
    _gc(data_dir, "active_prompt_*.json", _MARKER_MAX_AGE_SEC)


def _root_matches(left: str, right: str) -> bool:
    if not left or not right:
        return False
    try:
        a, b = os.path.realpath(left), os.path.realpath(right)
    except Exception:
        return left == right
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)


def resolve_conversation(tool: str, args: Any, workspace: str = "") -> Tuple[str, bool]:
    """Return `(conversation_id, exact)` for this MCP tool call.

    exact=True means a per-call marker matched both the tool and the args hash.
    exact=False can still return an id when exactly one prompt marker is live
    for the workspace. `("", False)` means unbound.
    """
    data_dir = _data_dir()
    now = time.time()
    base = tool_base(tool)
    digest = args_digest(args)
    candidates = []
    for path in glob.glob(os.path.join(data_dir, "active_conv_*.json")):
        payload = _read_marker(path)
        if not payload:
            continue
        try:
            if now - float(payload.get("ts") or 0) > _TOOL_TTL_SEC:
                continue
        except (TypeError, ValueError):
            continue
        if str(payload.get("tool_base") or "") != base:
            continue
        candidates.append(payload)
    if candidates:
        exact = [c for c in candidates if str(c.get("args_hash") or "") == digest]
        pool = exact or candidates
        ids = {str(c.get("conversation_id") or "") for c in pool}
        ids.discard("")
        if len(ids) == 1:
            return next(iter(ids)), bool(exact)
        # Two conversations produced a candidate for this tool; without an
        # exact args-hash match there is no safe way to tell which one is live.
        # Never pick the newest: that is the cross-window borrow the footer
        # must not repeat.
        return "", False

    prompts = []
    for path in glob.glob(os.path.join(data_dir, "active_prompt_*.json")):
        payload = _read_marker(path)
        if not payload:
            continue
        try:
            if now - float(payload.get("ts") or 0) > _PROMPT_TTL_SEC:
                continue
        except (TypeError, ValueError):
            continue
        if workspace and not _root_matches(str(payload.get("root") or ""), workspace):
            continue
        prompts.append(payload)
    ids = {str(item.get("conversation_id") or "") for item in prompts}
    ids.discard("")
    if len(ids) == 1:
        return next(iter(ids)), False
    return "", False


def clear_conversation(conversation_id: str) -> None:
    """Drop this conversation's markers on a final Stop."""
    if not conversation_id:
        return
    data_dir = _data_dir()
    for pattern in ("active_conv_*.json", "active_prompt_*.json"):
        for path in glob.glob(os.path.join(data_dir, pattern)):
            payload = _read_marker(path)
            if payload and str(payload.get("conversation_id") or "") == str(conversation_id):
                try:
                    os.unlink(path)
                except OSError:
                    pass
