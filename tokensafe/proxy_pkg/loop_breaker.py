"""Proxy-stage Stuck / Duplicate-Call Loop Breaker (Stage 1.58).

Appends a concise 1-line advisory strictly to the trailing ``role: "tool"``
message (100% KV-cache safe — earlier prefix bytes never change) when the
agent is stuck in either:
1. 2x consecutive identical read-only tool call (same name + canonical args)
   with no intervening write/edit calls.
2. 3x consecutive identical tool error signature.

Kill switch: ``TOKENSAFE_LOOP_BREAKER=0`` (default ON).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

LOOP_MARKER = "[TokenSafe Loop Breaker:"

_READ_ONLY_NAMES = frozenset({
    "smart_read_file", "read_file", "Read", "view_file",
    "scoped_search", "grep", "Grep", "glob", "Glob", "LS", "list_dir",
    "repo_map", "get_architecture_graph", "get_api_surface",
    "explore", "oumv",
})
_WRITE_MARKERS = (
    "edit", "write", "apply_edits", "mutate", "bash", "shell", "run_command",
    "exec", "delete", "create", "patch", "rename", "move_range", "run_tests",
)
_ERROR_HINT_RE = re.compile(
    r"(?:\berror\b|\bfailed\b|\bfailure\b|\btraceback\b|\bexception\b|"
    r"\bassertionerror\b|syntaxerror|typeerror|keyerror|attributeerror|"
    r"exit code [1-9]|✗|✖)",
    re.IGNORECASE,
)
_LINE_NUM_RE = re.compile(r"\bline \d+\b|:\d+(?::\d+)?", re.IGNORECASE)
_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?")


def _enabled() -> bool:
    raw = os.environ.get("TOKENSAFE_LOOP_BREAKER", "1")
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _append_to_tail(msg: Dict[str, Any], note: str) -> None:
    content = msg.get("content")
    if isinstance(content, list):
        content = list(content)
        content.append({"type": "text", "text": f"\n{note}"})
        msg["content"] = content
    else:
        base = str(content or "")
        msg["content"] = f"{base}\n{note}" if base else note


def _is_read_only_tool(name: str) -> bool:
    if name in _READ_ONLY_NAMES:
        return True
    low = name.lower()
    if any(m in low for m in _WRITE_MARKERS):
        return False
    return low.startswith(("read", "get_", "list_", "search", "find_"))


def _args_sig(name: str, args: Any) -> str:
    try:
        canon = json.dumps(args or {}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        canon = str(args or "")
    return hashlib.sha256(f"{name}\0{canon}".encode("utf-8", errors="replace")).hexdigest()[:16]


def _error_signature(msg: Dict[str, Any]) -> Optional[str]:
    text = _result_text(msg.get("content"))
    if not text:
        return None
    if not (msg.get("_tokensafe_is_error") or _ERROR_HINT_RE.search(text[:2500])):
        return None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(LOOP_MARKER):
            continue
        if _ERROR_HINT_RE.search(s):
            norm = _TS_RE.sub("<ts>", s)
            norm = _LINE_NUM_RE.sub("<loc>", norm)
            norm = re.sub(r"\s+", " ", norm)[:140].lower()
            return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]
    return None


def detect_and_nudge_loop(
    messages: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Detect repeated identical read-only calls (2x) or identical errors (3x) at the tail."""
    stats: Dict[str, Any] = {"nudged": False, "kind": "", "count": 0, "tool": ""}
    if not messages or not _enabled():
        return messages, stats
    tail = messages[-1]
    if not isinstance(tail, dict) or tail.get("role") != "tool":
        return messages, stats
    tail_text = _result_text(tail.get("content"))
    if LOOP_MARKER in tail_text:
        return messages, stats

    # Collect trailing assistant tool calls and tool results
    from tokensafe.result_ledger import _assistant_tool_calls

    all_calls: List[Tuple[str, str, Dict[str, Any]]] = []
    tool_msgs: List[Dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        r = m.get("role")
        if r == "assistant":
            for cid, tname, targs in _assistant_tool_calls(m):
                if tname:
                    all_calls.append((cid, tname, targs))
        elif r == "tool":
            tool_msgs.append(m)

    # Check 1: 2 consecutive identical read-only calls (with no write between them)
    if len(all_calls) >= 2:
        _, name_prev, args_prev = all_calls[-2]
        _, name_last, args_last = all_calls[-1]
        if (
            name_prev == name_last
            and _is_read_only_tool(name_last)
            and _args_sig(name_prev, args_prev) == _args_sig(name_last, args_last)
        ):
            # Ignore `oumv` mutate/verify/build/preview even though name is `oumv`
            act = str((args_last or {}).get("action") or "").lower()
            if name_last != "oumv" or act in ("", "status", "observe", "brief", "understand", "graph", "index", "diagnose"):
                note = (
                    f"{LOOP_MARKER} identical read-only call `{name_last}` repeated 2× — "
                    "reuse the previous result instead of re-reading, or narrow/change approach.]"
                )
                _append_to_tail(tail, note)
                stats.update({"nudged": True, "kind": "duplicate_read", "count": 2, "tool": name_last})
                return messages, stats

    # Check 2: 3 consecutive identical tool error signatures
    if len(tool_msgs) >= 3:
        sigs = [_error_signature(m) for m in tool_msgs[-3:]]
        if sigs[0] and sigs[0] == sigs[1] == sigs[2]:
            note = (
                f"{LOOP_MARKER} identical tool error repeated 3× — stop retrying the same arguments; "
                "inspect the root cause or switch strategy.]"
            )
            _append_to_tail(tail, note)
            stats.update({"nudged": True, "kind": "repeated_error", "count": 3, "tool": ""})
            return messages, stats

    return messages, stats
