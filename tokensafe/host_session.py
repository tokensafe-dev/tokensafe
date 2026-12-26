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
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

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
    "tokensafe:",
    "tokensafe/",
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
    except Exception as _ts_exc:
        _ts_record_swallowed('host_session', _ts_exc)
    return path


def tool_base(name: str) -> str:
    """Normalize a host tool name to the MCP tool name (`smart_read_file`)."""
    clean = str(name or "").strip()
    # Some hosts namespace an MCP tool as `tokensafe:smart_read_file` or
    # `tokensafe/smart_read_file` (colon/slash, not just prefix underscores).
    lowered = clean.lower()
    for prefix in _TOOL_PREFIXES:
        if lowered.startswith(prefix):
            clean = clean[len(prefix):]
            break
    return clean.strip()


_MCP_BRIDGE_TOOLS = frozenset({"call_mcp_tool", "callmcptool", "mcp_call_tool", "mcp_call"})


def normalize_mcp_call(tool: str, args: Any) -> Any:
    """Unwrap a host's generic MCP bridge tool into the real tool name + args.

    Antigravity's PreToolUse hook reports an MCP invocation as
    ``toolCall.name="call_mcp_tool"`` with
    ``args={"Name": "tokensafe:smart_read_file", "Arguments": {...}}``. The MCP
    server sees the inner tool and inner arguments, so recording the outer
    marker made every per-call conversation binding miss. Unwrap it on both
    sides (hook write and server resolve) so the marker hash lines up.
    """
    if tool_base(tool).lower() not in _MCP_BRIDGE_TOOLS or not isinstance(args, dict):
        return tool, args
    inner_name = ""
    for key in ("ToolName", "Name", "name", "tool", "toolName", "tool_name", "mcp_tool", "mcpTool"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            inner_name = value.strip()
            break
    if not inner_name:
        return tool, args
    server_name = ""
    for key in ("ServerName", "serverName", "server_name", "server", "mcp_server", "mcpServer"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            server_name = value.strip()
            break
    if server_name and ":" not in inner_name and "/" not in inner_name and "__" not in inner_name:
        inner_name = f"{server_name}:{inner_name}"
    inner_args: Any = {}
    for key in ("Arguments", "arguments", "args", "input", "params"):
        if key in args:
            inner_args = args.get(key)
            break
    if isinstance(inner_args, str):
        try:
            parsed = json.loads(inner_args)
            if isinstance(parsed, dict):
                inner_args = parsed
        except Exception as _ts_exc:
            _ts_record_swallowed('host_session', _ts_exc)
    if not isinstance(inner_args, dict):
        inner_args = {}
    return inner_name, inner_args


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
    except Exception as _ts_exc:
        _ts_record_swallowed('host_session', _ts_exc)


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


def _host_chain(host_pid: Optional[int] = None) -> list:
    """Best-effort parent chain used to tell two host windows apart."""
    try:
        from tokensafe.proc_tree import parent_chain
        return list(parent_chain(host_pid))
    except Exception:
        return []


def record_tool_call(conversation_id: str, root: str, agent: str,
                     tool: str, args: Any,
                     host_pid: Optional[int] = None,
                     host_pid_chain: Optional[list] = None) -> None:
    """Write the marker the MCP server reads for this exact tool call."""
    if not conversation_id:
        return
    was_bridge = tool_base(tool).lower() in _MCP_BRIDGE_TOOLS
    tool, args = normalize_mcp_call(tool, args)
    if was_bridge and ":" in str(tool):
        srv = str(tool).split(":", 1)[0].strip().lower()
        if srv and "tokensafe" not in srv and srv != "oumv":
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
        "host_pid": int(host_pid) if host_pid else None,
        "host_pid_chain": list(host_pid_chain or _host_chain(host_pid)),
        "ts": time.time(),
    }
    name = hashlib.sha1(f"{conversation_id}:{base}:{digest}".encode("utf-8")).hexdigest()[:16]
    _write_marker(os.path.join(data_dir, f"active_conv_{name}.json"), marker)
    _gc(data_dir, "active_conv_*.json", _MARKER_MAX_AGE_SEC)


def record_prompt(conversation_id: str, root: str, agent: str,
                  host_pid: Optional[int] = None,
                  host_pid_chain: Optional[list] = None) -> None:
    """Write the single-live-conversation fallback marker."""
    if not conversation_id:
        return
    data_dir = _data_dir()
    name = hashlib.sha1(str(conversation_id).encode("utf-8")).hexdigest()[:16]
    _write_marker(os.path.join(data_dir, f"active_prompt_{name}.json"), {
        "conversation_id": str(conversation_id),
        "root": os.path.realpath(root) if root else "",
        "agent": str(agent or ""),
        "host_pid": int(host_pid) if host_pid else None,
        "host_pid_chain": list(host_pid_chain or _host_chain(host_pid)),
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


def _pid_chain_of(payload: Dict[str, Any]) -> set:
    chain = set()
    for item in payload.get("host_pid_chain") or []:
        try:
            chain.add(int(item))
        except (TypeError, ValueError):
            continue
    return chain


def _pid_match(payload: Dict[str, Any], my_chain: set) -> bool:
    # PID 1 is the common system parent (launchd/init); it says nothing about
    # which host window made the call. A shared Electron main process remains a
    # real ambiguity and must stay unresolved.
    mine = set(my_chain) - {1}
    other = _pid_chain_of(payload) - {1}
    return bool(mine and other and (mine & other))


def resolve_conversation_details(tool: str, args: Any,
                                 workspace: str = "",
                                 consume: bool = False) -> Tuple[str, bool, str]:
    """Return `(conversation_id, exact, reason)` for this MCP tool call.

    Precedence: an args-hash match wins; when two windows produced the same
    tool+args marker, the parent-PID chain breaks the tie; then a unique
    per-call marker; then a unique prompt marker (PID-matched first). An
    unresolved tie stays `("", False, reason)` so the footer never borrows
    another window's numbers.
    """
    data_dir = _data_dir()
    now = time.time()
    tool, args = normalize_mcp_call(tool, args)
    base = tool_base(tool)
    digest = args_digest(args)
    my_chain = _pid_chain_of({"host_pid_chain": _host_chain()})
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
        candidates.append((path, payload))
    if candidates:
        exact = [(p, c) for p, c in candidates if str(c.get("args_hash") or "") == digest]
        pid_exact = [(p, c) for p, c in exact if _pid_match(c, my_chain)]
        for pool, reason in ((pid_exact, "tool_marker_pid"), (exact, "tool_marker")):
            ids = {str(c.get("conversation_id") or "") for _p, c in pool}
            ids.discard("")
            if len(ids) == 1:
                if consume:
                    for marker_path, _c in pool:
                        try:
                            os.unlink(marker_path)
                        except OSError:
                            pass
                return next(iter(ids)), True, reason
        # No exact args-hash match: a unique per-call marker is still safe when
        # only one window produced it (or the PID chain selects one window).
        pid_candidates = [(p, c) for p, c in candidates if _pid_match(c, my_chain)]
        for pool, reason in (
            (pid_candidates, "tool_marker_pid_unique"),
            (candidates, "tool_marker_unique"),
        ):
            ids = {str(c.get("conversation_id") or "") for _p, c in pool}
            ids.discard("")
            if len(ids) == 1:
                return next(iter(ids)), False, reason
        return "", False, "ambiguous_tool_marker"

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
    pid_prompts = [item for item in prompts if _pid_match(item, my_chain)]
    for prompt_pool, reason in ((pid_prompts, "prompt_marker_pid"), (prompts, "prompt_marker")):
        ids = {str(item.get("conversation_id") or "") for item in prompt_pool}
        ids.discard("")
        if len(ids) == 1:
            return next(iter(ids)), False, reason
        if len(ids) > 1:
            return "", False, "ambiguous_prompt_marker"
    return "", False, "no_marker"


def live_conversations(workspace: str = "") -> int:
    """Distinct live conversations for this workspace (tool + prompt markers)."""
    data_dir = _data_dir()
    now = time.time()
    ids = set()
    for path in glob.glob(os.path.join(data_dir, "active_conv_*.json")):
        payload = _read_marker(path)
        if not payload:
            continue
        try:
            fresh = now - float(payload.get("ts") or 0) <= _TOOL_TTL_SEC
        except (TypeError, ValueError):
            fresh = False
        if fresh and (not workspace or _root_matches(str(payload.get("root") or ""), workspace)):
            cid = str(payload.get("conversation_id") or "")
            if cid:
                ids.add(cid)
    for path in glob.glob(os.path.join(data_dir, "active_prompt_*.json")):
        payload = _read_marker(path)
        if not payload:
            continue
        try:
            fresh = now - float(payload.get("ts") or 0) <= _PROMPT_TTL_SEC
        except (TypeError, ValueError):
            fresh = False
        if fresh and (not workspace or _root_matches(str(payload.get("root") or ""), workspace)):
            cid = str(payload.get("conversation_id") or "")
            if cid:
                ids.add(cid)
    return len(ids)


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
