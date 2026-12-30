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
_BENIGN_ERROR_RE = re.compile(
    r'(?:"error"\s*:\s*(?:null|false|""|\'\'|0)\b|'
    r'"errors"\s*:\s*\[\s*\]|'
    r"\b(?:0|no|zero)\s+(?:errors?|failures?|failed)\b|"
    r"\berror\s*:\s*(?:none|null|false|0)\b)",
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


def _clone_messages_with_note(
    messages: List[Dict[str, Any]],
    tail: Dict[str, Any],
    tail_target: Dict[str, Any],
    note: str,
) -> List[Dict[str, Any]]:
    new_messages = list(messages)
    if tail_target is tail:
        new_tail = dict(tail)
        _append_to_tail(new_tail, note)
        new_messages[-1] = new_tail
        return new_messages
    new_tail = dict(tail)
    content = tail.get("content")
    if isinstance(content, list):
        new_content = list(content)
        for idx in range(len(new_content) - 1, -1, -1):
            if new_content[idx] is tail_target:
                new_blk = dict(tail_target)
                _append_to_tail(new_blk, note)
                new_content[idx] = new_blk
                break
        new_tail["content"] = new_content
    new_messages[-1] = new_tail
    return new_messages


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


def _extract_assistant_tool_calls(msg: Dict[str, Any]) -> List[Tuple[str, str, Dict[str, Any]]]:
    from tokensafe.result_ledger import _assistant_tool_calls
    calls = list(_assistant_tool_calls(msg))
    content = msg.get("content")
    if isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "tool_use":
                cid = str(blk.get("id") or "")
                name = str(blk.get("name") or "")
                raw_inp = blk.get("input")
                inp: Dict[str, Any] = raw_inp if isinstance(raw_inp, dict) else {}
                if name:
                    calls.append((cid, name, inp))
    return calls


def _anthropic_tool_result_blocks(msg: Dict[str, Any]) -> List[Dict[str, Any]]:
    if msg.get("role") != "user":
        return []
    content = msg.get("content")
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]


def _error_signature_text(text: str, is_error: bool = False) -> Optional[str]:
    if not text:
        return None
    first_non_empty = ""
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(LOOP_MARKER):
            continue
        if not first_non_empty:
            first_non_empty = s
        scrubbed = _BENIGN_ERROR_RE.sub("", s)
        if _ERROR_HINT_RE.search(scrubbed):
            norm = _TS_RE.sub("<ts>", s)
            norm = _LINE_NUM_RE.sub("<loc>", norm)
            norm = re.sub(r"\s+", " ", norm)[:140].lower()
            return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]
    if is_error and first_non_empty:
        norm = _TS_RE.sub("<ts>", first_non_empty)
        norm = _LINE_NUM_RE.sub("<loc>", norm)
        norm = re.sub(r"\s+", " ", norm)[:140].lower()
        return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]
    return None


def _error_signature(msg: Dict[str, Any]) -> Optional[str]:
    return _error_signature_text(_result_text(msg.get("content")), is_error=bool(msg.get("_tokensafe_is_error")))


def detect_and_nudge_loop(
    messages: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Detect repeated identical read-only calls (2x) or identical errors (3x) at the tail."""
    stats: Dict[str, Any] = {"nudged": False, "kind": "", "count": 0, "tool": ""}
    if not messages or not _enabled():
        return messages, stats
    tail = messages[-1]
    if not isinstance(tail, dict):
        return messages, stats
    tail_role = tail.get("role")
    tail_target: Optional[Dict[str, Any]] = None
    if tail_role == "tool":
        tail_target = tail
    elif tail_role == "user":
        tr_blocks = _anthropic_tool_result_blocks(tail)
        if tr_blocks:
            tail_target = tr_blocks[-1]
    if tail_target is None:
        return messages, stats
    tail_text = _result_text(tail_target.get("content"))
    if LOOP_MARKER in tail_text:
        return messages, stats

    all_calls: List[Tuple[int, str, str, Dict[str, Any]]] = []
    tool_items: List[Tuple[int, str, bool]] = []
    results_by_id: Dict[str, Tuple[str, bool]] = {}
    seq_idx = 0
    for m in messages:
        if not isinstance(m, dict):
            continue
        r = m.get("role")
        if r == "assistant":
            for cid, tname, targs in _extract_assistant_tool_calls(m):
                if tname:
                    all_calls.append((seq_idx, cid, tname, targs))
                    seq_idx += 1
        elif r == "tool":
            item = (_result_text(m.get("content")), bool(m.get("_tokensafe_is_error")))
            tool_items.append((seq_idx, item[0], item[1]))
            tc_id = str(m.get("tool_call_id") or "")
            if tc_id:
                results_by_id[tc_id] = item
            seq_idx += 1
        elif r == "user":
            tr_blocks = _anthropic_tool_result_blocks(m)
            if tr_blocks:
                for blk in tr_blocks:
                    item = (_result_text(blk.get("content")), bool(blk.get("is_error")))
                    tool_items.append((seq_idx, item[0], item[1]))
                    tu_id = str(blk.get("tool_use_id") or "")
                    if tu_id:
                        results_by_id[tu_id] = item
                    seq_idx += 1
            else:
                all_calls.clear()
                tool_items.clear()
                results_by_id.clear()

    # Check 1: 2 consecutive identical read-only calls (with no write between them)
    if len(all_calls) >= 2:
        _, cid_prev, name_prev, args_prev = all_calls[-2]
        _, _cid_last, name_last, args_last = all_calls[-1]
        _low_name = (name_last or "").lower()
        _is_poll = any(tok in _low_name for tok in ("status", "poll", "wait", "progress", "health"))
        if cid_prev and cid_prev in results_by_id:
            _prev_errored = bool(results_by_id[cid_prev][1])
        else:
            _prev_errored = len(tool_items) >= 2 and bool(tool_items[-2][2])
        if (
            name_prev == name_last
            and not _is_poll
            and not _prev_errored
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
                messages = _clone_messages_with_note(messages, tail, tail_target, note)
                stats.update({"nudged": True, "kind": "duplicate_read", "count": 2, "tool": name_last})
                return messages, stats

    # Check 2: 3 consecutive identical REAL tool errors (is_error=True or leading error line;
    # never successful reads whose source code merely contains 'error' / 'except Exception:').
    def _looks_like_tool_error(txt: str, is_err: bool) -> bool:
        if is_err:
            return True
        for _ln in (txt or "").splitlines():
            _s = _ln.strip()
            if not _s or _s.startswith(LOOP_MARKER):
                continue
            return bool(re.match(r"^(?:Error:|ERROR\b|Traceback\b|FAILED\b|fatal:|Exception:|panic:|exit code [1-9])", _s))
        return False

    _same_tool_recent = True
    if len(all_calls) >= 3:
        _recent_names = [tname for _s, _c, tname, _a in all_calls[-3:]]
        _same_tool_recent = max(_recent_names.count(n) for n in set(_recent_names)) >= 2
    if (
        _same_tool_recent
        and len(tool_items) >= 3
        and all(_looks_like_tool_error(txt, is_err) for _s, txt, is_err in tool_items[-3:])
    ):
        sigs = [_error_signature_text(txt, is_error=is_err) for _s, txt, is_err in tool_items[-3:]]
        if sigs[0] and sigs[0] == sigs[1] == sigs[2]:
            note = (
                f"{LOOP_MARKER} identical tool error repeated 3× — stop retrying the same arguments; "
                "inspect the root cause or switch strategy.]"
            )
            messages = _clone_messages_with_note(messages, tail, tail_target, note)
            stats.update({"nudged": True, "kind": "repeated_error", "count": 3, "tool": ""})
            return messages, stats

    # Check 3: Semantic edit-fail loop (3 recent edits to the same normalized file with real errors)
    _edit_names = {"edit", "edit_file", "write", "write_file", "apply_edits", "patch", "str_replace", "str_replace_editor"}
    edit_targets: List[Tuple[int, str]] = []
    for _sidx, _cid, tname, targs in all_calls[-6:]:
        tn_low = (tname or "").lower().split("__")[-1].split(":")[-1]
        if tn_low in _edit_names:
            if isinstance(targs, dict):
                p = targs.get("path") or targs.get("file_path") or ""
                if not p and isinstance(targs.get("edits"), list) and targs["edits"] and isinstance(targs["edits"][0], dict):
                    p = targs["edits"][0].get("path") or ""
                if p:
                    edit_targets.append((_sidx, os.path.normcase(os.path.normpath(str(p)))))
    if len(edit_targets) >= 3 and len({fp for _s, fp in edit_targets[-3:]}) == 1 and len(tool_items) >= 3:
        first_edit_seq = edit_targets[-3][0]
        err_sigs = [
            s for s in (
                _error_signature_text(txt, is_error=is_err)
                for _sidx, txt, is_err in tool_items[-3:]
                if _sidx >= first_edit_seq
            ) if s
        ]
        if len(err_sigs) >= 2 and err_sigs[-1] and err_sigs[-2] == err_sigs[-1]:
            stuck_file = os.path.basename(edit_targets[-1][1])
            note = (
                f"{LOOP_MARKER} semantic edit-fail loop on `{stuck_file}` (3× edits, same error) — "
                "stop patching blindly; record dead-end in mistakes and re-evaluate root cause or ask user.]"
            )
            messages = _clone_messages_with_note(messages, tail, tail_target, note)
            stats.update({"nudged": True, "kind": "semantic_edit_fail_loop", "count": 3, "tool": stuck_file})
            return messages, stats

    return messages, stats
