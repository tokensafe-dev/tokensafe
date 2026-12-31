"""Executable enforcement of the TokenSafe MCP protocol.

The protocol used to live only in the system prompt: terminal ``grep``/``find``
were blocked, but raw reads, native searches, shell ``cat`` and multi-file edits
went through untouched. This module makes the rule observable (``MCP_BYPASS``
events), reminds the agent on the next turn, and in ``deny`` mode redirects the
four highest-cost bypasses to the MCP tools.

Mode precedence: ``TOKENSAFE_MCP_ENFORCEMENT`` env > ``data/config.json``
``mcp_enforcement`` > ``advise``. Every entry point is fail-open: a broken
config or metrics DB must never block the host.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import shlex
import time
from typing import Any, Dict, List, Optional, Tuple

MODE_OFF = "off"
MODE_ADVISE = "advise"
MODE_DENY = "deny"
_MODES = (MODE_OFF, MODE_ADVISE, MODE_DENY)

DEFAULT_MIN_LINES = 250
DEFAULT_MIN_BYTES = 8000
DEFAULT_MAX_DENIALS = 3
DEFAULT_MAX_BOUNDED_LINES = 200
# Per-agent defaults for unbounded code reads. ZCode serves a 64-message
# window and its sessions read 150-400 line TSX files whole; the generic
# 250-line/8KB bar let all but one slip by (session 37f4b0ab, 2026-12-15).
_AGENT_READ_THRESHOLDS = {
    "zcode": {"min_lines": 120, "min_bytes": 4000},
}
REPEAT_READ_MIN_LINES = 50
REPEAT_READ_MIN_BYTES = 1500

CODE_EXTS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".kt", ".swift",
    ".c", ".cpp", ".h", ".hpp", ".cs", ".rb", ".php", ".vue", ".svelte",
    ".gd", ".gdshader", ".lua", ".zig", ".dart", ".scala", ".ex", ".exs",
    ".clj", ".r", ".jl", ".sql", ".sh", ".bash", ".zsh",
}
WIDE_READ_EXTS = CODE_EXTS | {".css", ".scss", ".sass", ".less"}
DOC_DATA_EXTS = frozenset({".md", ".txt", ".log", ".json", ".yaml", ".yml", ".toml", ".xml", ".csv"})
LARGE_DOC_MIN_LINES = 250
LARGE_DOC_MIN_BYTES = 16000
LARGE_DOC_HARD_BYTES = 64000

# Modern MCP surface plus the legacy FULL_TOOLS names. Bare ambiguous host
# names (list_dir, grep, glob) are deliberately excluded: a host's native
# list_dir must never count as a TokenSafe MCP call.
_MCP_MODERN = frozenset({
    "smart_read_file", "scoped_search", "apply_edits", "repo_map",
    "session_context", "oumv", "run_helper", "review_gatekeeper",
    "edit_file", "delete_range", "move_range", "rename_symbol",
})
_MCP_LEGACY = frozenset({
    "smart_bundle", "get_architecture_graph", "get_api_surface",
    "compress_prompt", "context_budget", "compact_conversation",
    "sanitize_command", "slice_diff", "get_token_savings_metrics",
    "guard_inspect", "expand_ref", "read_web_page", "query_dependency",
    "slice_external_type", "optimize_image", "prune_superseded",
    "get_mistakes", "oumv_status", "oumv_observe", "oumv_understand",
    "oumv_mutate", "oumv_verify", "oumv_graph", "batch_search",
})
_MCP_BARE_SAFE = _MCP_MODERN | _MCP_LEGACY

_TARGET_PREFIX_RE = re.compile(r"^(?:mcp_+)?(?:tokensafe_+)+([a-z0-9_]+)$")

_READ_BOUND_KEYS = (
    "offset", "limit", "StartLine", "EndLine", "startLine", "endLine",
    "start_line", "end_line",
)
_READ_PATH_KEYS = ("file_path", "Path", "path", "FilePath", "TargetFile")
_SHELL_READ_TOKENS = ("cat", "bat", "less", "more")
_SHELL_BOUNDED_READ_TOKENS = ("head", "tail")
_SHELL_SCRIPT_READ_TOKENS = ("sed", "awk")
_NATIVE_SEARCH_NAMES = frozenset({"grep_search", "grep", "search_codebase", "codebase_search"})
_MULTI_FILE_EDIT_NAMES = frozenset({"multi_replace_file_content", "multi_file_edit", "apply_patch", "applypatch"})
_NATIVE_EDIT_NAMES = frozenset({"edit", "multiedit", "edit_file", "replace_file_content"})

_EVENT_BYPASS = "MCP_BYPASS"
_EVENT_MCP_USED = "MCP_TOOL_USED"
_EVENT_DEGRADED = "MCP_ENFORCEMENT_DEGRADED"
_EVENT_AUDIT = "MCP_PROTOCOL_AUDIT"
_EVENT_SHELL_BOUNDED = "SHELL_BOUNDED_READ"
_EVENT_SHELL_SCRIPT = "SHELL_SCRIPT_READ"
_PYTHON_TOKENS = ("python", "python3", "python2", "py", "pypy3")

REMINDER_TEXT = (
    "[TokenSafe MCP protocol] A raw code-inspection call bypassed the TokenSafe tools. Route it through:\n"
    "• tokensafe:smart_read_file(path, symbol) — code reads (bounds or force_full when needed)\n"
    "• tokensafe:scoped_search(query, path='.', scope='code') — search (batch queries supported)\n"
    "• tokensafe:apply_edits(edits=[...]) — multi-file edits with inline verification\n"
    "• the oumv tool (action='status'|'brief'|'understand') — supported stacks"
)

# Write/Edit bypasses get their own instruction: telling the model to route an
# edit through smart_read_file/scoped_search names no editing tool and reads
# as a reminder about the wrong action.
WRITE_REMINDER_TEXT = (
    "[TokenSafe MCP protocol] A raw write/edit call bypassed the TokenSafe tools. Route it through:\n"
    "• tokensafe:apply_edits(edits=[{path, hunks:[{target, replacement}]}]) — the same hunks, "
    "inline verification and the project's tests in the same call; a brand-new file uses "
    "create='<contents>'\n"
    "• tokensafe:edit_file(path, hunks=[...]) — single-file shorthand\n"
    "Collect every file of the turn into ONE apply_edits call instead of retrying the native "
    "Edit/Write tool."
)

BLOCKED_WRITE_REMINDER_TEXT = (
    "[TokenSafe MCP protocol] A raw write/edit call was blocked by enforcement. Route it through:\n"
    "• tokensafe:apply_edits(edits=[{path, hunks:[{target, replacement}]}]) — the same hunks, "
    "inline verification and the project's tests in the same call; a brand-new file uses "
    "create='<contents>'\n"
    "• tokensafe:edit_file(path, hunks=[...]) — single-file shorthand\n"
    "Collect every file of the turn into ONE apply_edits call instead of retrying the native "
    "Edit/Write tool."
)


def _data_dir() -> str:
    from tokensafe.paths import resolve_data_dir
    return resolve_data_dir()


def _read_config() -> Dict[str, Any]:
    try:
        with open(os.path.join(_data_dir(), "config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _config_block() -> Dict[str, Any]:
    raw = _read_config().get("mcp_enforcement")
    if isinstance(raw, str):
        return {"mode": raw}
    return raw if isinstance(raw, dict) else {}


def enforcement_mode() -> str:
    """off | advise | deny (env wins over data/config.json; default advise)."""
    env = os.environ.get("TOKENSAFE_MCP_ENFORCEMENT", "").strip().lower()
    if env in _MODES:
        return env
    mode = str(_config_block().get("mode") or "").strip().lower()
    return mode if mode in _MODES else MODE_ADVISE


def _as_bool(value: Any, default: bool = False) -> bool:
    """Config JSON may carry 'false'/'0' strings; bool('false') is True."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in ("0", "false", "no", "off", "disabled", "none", "")


def _options(agent: str = "") -> Dict[str, Any]:
    block = _config_block()
    agent_defaults = _AGENT_READ_THRESHOLDS.get(str(agent or "").strip().lower()) or {}
    min_lines = block.get("min_lines")
    if min_lines in (None, ""):
        min_lines = agent_defaults.get("min_lines") or DEFAULT_MIN_LINES
    min_bytes = block.get("min_bytes")
    if min_bytes in (None, ""):
        min_bytes = agent_defaults.get("min_bytes") or DEFAULT_MIN_BYTES
    return {
        "min_lines": int(min_lines or DEFAULT_MIN_LINES),
        "min_bytes": int(min_bytes or DEFAULT_MIN_BYTES),
        "max_denials_before_degrade": int(
            block.get("max_denials_before_degrade") or DEFAULT_MAX_DENIALS
        ),
        "deny_native_search": _as_bool(block.get("deny_native_search"), True),
        "deny_shell_read": _as_bool(block.get("deny_shell_read"), True),
        "deny_multi_file_edit": _as_bool(block.get("deny_multi_file_edit"), True),
        "deny_native_edit": _as_bool(block.get("deny_native_edit"), True),
        # Config gate for the native-Read redirect: false keeps recording and
        # advising the bypass but never denies the host's own Read.
        "redirect_native_read": _as_bool(
            os.environ.get("TOKENSAFE_NATIVE_READ_REDIRECT", block.get("redirect_native_read")),
            True,
        ),
    }


def _sha16(value: str) -> str:
    import hashlib
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _real_workspace(workspace: str = "") -> str:
    try:
        from tokensafe.paths import get_active_workspace
        ws = workspace or get_active_workspace() or ""
        return os.path.realpath(ws) if ws and os.path.isdir(ws) else ""
    except Exception:
        return ""


def _in_workspace(path: str, workspace: str) -> bool:
    ws = _real_workspace(workspace)
    if not ws:
        return False
    try:
        return os.path.commonpath([ws, os.path.realpath(path)]) == ws
    except Exception:
        return False


def normalize_mcp_tool(name: str) -> str:
    """Returns the TokenSafe MCP tool name for a host-qualified tool name.

    Understands ``mcp__tokensafe__smart_read_file``, ``tokensafe:scoped_search``,
    ``mcp_tokensafe_smart_read_file``, ``mcp_tokensafe_tokensafe_oumv`` and the
    bare modern/legacy names. Returns "" for host-native tools.
    """
    raw = str(name or "").strip().lower()
    if not raw:
        return ""
    parts = re.split(r"[:/]+|__", raw)
    if len(parts) >= 2:
        prefix = " ".join(parts[:-1]).strip()
        if prefix and "tokensafe" not in prefix and prefix != "oumv":
            return ""
    tail = parts[-1].strip()
    # `edit_file` is also a host-native editor name (Antigravity, Cursor), so a
    # BARE `edit_file` must never count as a TokenSafe MCP call; only the
    # qualified mcp__tokensafe__edit_file form does.
    if tail == "edit_file" and raw == tail:
        return ""
    if tail in _MCP_BARE_SAFE:
        return tail
    match = _TARGET_PREFIX_RE.match(tail)
    if match:
        candidate = match.group(1)
        if candidate in _MCP_BARE_SAFE:
            return candidate
    if raw.startswith(("oumv_", "oumv:")) and re.match(r"oumv[:_][a-z]+$", raw):
        return "oumv"
    return ""


def is_tokensafe_mcp_tool(name: str) -> bool:
    return bool(normalize_mcp_tool(name))


def _tracker(tracker: Optional[Any] = None):
    if tracker is not None:
        return tracker
    try:
        from tokensafe.metrics import MetricsTracker
        return MetricsTracker()
    except Exception:
        return None


def _record(tracker: Optional[Any], session_id: str, event_type: str,
            original_tokens: int = 0, optimized_tokens: int = 0,
            details: Optional[Dict[str, Any]] = None) -> None:
    tr = _tracker(tracker)
    if tr is None:
        return
    try:
        tr.record_event(
            session_id=session_id or "default_session",
            event_type=event_type,
            original_tokens=original_tokens,
            optimized_tokens=optimized_tokens,
            details=details or {},
            measurement="estimated",
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('protocol_enforcement', _ts_exc)


def _allow() -> Dict[str, Any]:
    return {"decision": "allow", "reason": "", "saved_tokens": 0, "kind": ""}


def _verdict(decision: str, reason: str, kind: str, saved_tokens: int = 0) -> Dict[str, Any]:
    return {
        "decision": decision,
        "reason": reason,
        "saved_tokens": max(0, int(saved_tokens or 0)),
        "kind": kind,
    }


def _alive_markers(workspace: str) -> list:
    data_dir = _data_dir()
    paths = [os.path.join(data_dir, ".mcp_alive")]
    ws = _real_workspace(workspace)
    if ws:
        paths.append(os.path.join(data_dir, f".mcp_alive_{_sha16(ws)}"))
    return paths


def mark_mcp_server_alive(workspace: str = "") -> None:
    """Touches the cross-process liveness marker read by the hooks."""
    try:
        data_dir = _data_dir()
        os.makedirs(data_dir, exist_ok=True)
        for path in _alive_markers(workspace):
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(str(time.time()))
            except Exception as _ts_exc:
                _ts_record_swallowed('protocol_enforcement', _ts_exc)
    except Exception as _ts_exc:
        _ts_record_swallowed('protocol_enforcement', _ts_exc)


def mcp_alive_since(timestamp: float, workspace: str = "") -> bool:
    """True when the MCP server touched a marker at/after ``timestamp``."""
    try:
        for path in _alive_markers(workspace):
            if os.path.isfile(path) and os.path.getmtime(path) >= float(timestamp or 0):
                return True
    except Exception as _ts_exc:
        _ts_record_swallowed('protocol_enforcement', _ts_exc)
    return False


def mcp_recently_alive(workspace: str = "", max_age_sec: float = 600.0) -> bool:
    return mcp_alive_since(time.time() - float(max_age_sec), workspace)


def _first_event_epoch(tracker: Optional[Any], session_id: str) -> float:
    tr = _tracker(tracker)
    if tr is None:
        return 0.0
    try:
        raw = tr.get_first_event_timestamp(session_id)
        if not raw:
            return 0.0
        from tokensafe.timeutil import stored_ts_epoch

        epoch = stored_ts_epoch(raw)
        return epoch if epoch is not None else 0.0
    except Exception:
        return 0.0


def _count(tracker: Optional[Any], session_id: str, event_type: str) -> int:
    tr = _tracker(tracker)
    if tr is None:
        return 0
    try:
        return int(tr.count_events(session_id, event_type) or 0)
    except Exception:
        return 0


def _count_denials(tracker: Optional[Any], session_id: str) -> int:
    """Strict denials only: advise/degraded bypasses must not fuel the degrade
    ladder when a session switches from advise to deny mode."""
    tr = _tracker(tracker)
    if tr is None:
        return 0
    try:
        counter = getattr(tr, "count_events_by_action", None)
        if callable(counter):
            return int(counter(session_id, _EVENT_BYPASS, "deny") or 0)
    except Exception as _ts_exc:
        _ts_record_swallowed('protocol_enforcement', _ts_exc)
    return _count(tr, session_id, _EVENT_BYPASS)


def _should_degrade(tracker: Optional[Any], session_id: str, kind: str,
                    denials: int, workspace: str = "") -> bool:
    """Strict mode must not brick a session whose MCP server never answered.

    A live server is proof the tools are reachable, so strict keeps denying.
    Otherwise the first ``max_denials_before_degrade`` calls still deny (the
    model gets the redirect), then the session falls back to advise.
    """
    if mcp_recently_alive(workspace):
        return False
    tr = _tracker(tracker)
    try:
        if tr is not None and tr.get_last_event(session_id, _EVENT_DEGRADED):
            return True
    except Exception as _ts_exc:
        _ts_record_swallowed('protocol_enforcement', _ts_exc)
    if denials < _options()["max_denials_before_degrade"]:
        return False
    _record(tr, session_id, _EVENT_DEGRADED, details={"kind": kind, "denials": denials})
    return True


def _resolve_path(tool_input: Dict[str, Any], cwd: str = "") -> str:
    raw = ""
    for key in _READ_PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            raw = value.strip()
            break
    if not raw:
        return ""
    if os.path.isabs(raw):
        return raw
    return os.path.abspath(os.path.join(cwd or os.getcwd(), raw))


def _repeat_read_entry(session_id: str, path: str) -> Optional[Dict[str, Any]]:
    """The stored read_dedupe entry when this session already Read this file."""
    if not session_id:
        return None
    try:
        from tokensafe.paths import resolve_data_dir
        state_path = os.path.join(resolve_data_dir(), "read_dedupe.json")
        with open(state_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            return None
        prefix = f"{session_id}::{os.path.realpath(path)}::"
        for key, entry in state.items():
            if str(key).startswith(prefix) and isinstance(entry, dict):
                return entry
    except Exception:
        return None
    return None


def _repeat_read_in_session(session_id: str, path: str) -> bool:
    """True when this session already Read this exact file (any range)."""
    return _repeat_read_entry(session_id, path) is not None


def _max_bounded_lines() -> int:
    raw = os.environ.get("TOKENSAFE_MAX_BOUNDED_READ_LINES")
    if raw not in (None, ""):
        try:
            return max(50, int(raw))
        except (TypeError, ValueError):
            return DEFAULT_MAX_BOUNDED_LINES
    try:
        from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
        _qa = _qa_eval()
        if _qa.enabled and _qa.gear >= 1:
            return {1: 150, 2: 100, 3: 80}.get(_qa.gear, DEFAULT_MAX_BOUNDED_LINES)
    except Exception:
        pass
    return DEFAULT_MAX_BOUNDED_LINES


def _extract_read_bounds(tool_input: Dict[str, Any]) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    def _to_int(val: Any) -> Optional[int]:
        if val is None or val == "":
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    start = None
    for k in ("StartLine", "startLine", "start_line", "offset"):
        start = _to_int(tool_input.get(k))
        if start is not None:
            break
    end = None
    for k in ("EndLine", "endLine", "end_line"):
        end = _to_int(tool_input.get(k))
        if end is not None:
            break
    limit = _to_int(tool_input.get("limit"))
    return start, end, limit


def read_facts(tool_input: Dict[str, Any], cwd: str = "",
               agent: str = "", session_id: str = "") -> Optional[Dict[str, Any]]:
    """Facts for an unbounded or overly wide read of a large code/CSS file, else None.

    A repeated Read of the same code file within one session counts as a
    bypass at a lower size floor (REPEAT_READ_MIN_*): the context already
    holds the first copy."""
    if not isinstance(tool_input, dict):
        return None
    has_any_bound = any(tool_input.get(key) is not None for key in _READ_BOUND_KEYS)
    max_bounded = _max_bounded_lines()
    is_wide_range = False
    if has_any_bound:
        start, end, limit = _extract_read_bounds(tool_input)
        if limit is not None and limit <= max_bounded:
            return None
        if start is not None and end is not None:
            span = end - start + 1
            if 0 < span <= max_bounded:
                return None
            is_wide_range = True
        elif start is not None and end is None and limit is None:
            # StartLine without EndLine/limit reads to EOF unless clamped.
            is_wide_range = True
        elif limit is not None and limit > max_bounded:
            is_wide_range = True
        else:
            return None
    path = _resolve_path(tool_input, cwd)
    if not path or not os.path.isfile(path):
        return None
    ext = os.path.splitext(path)[1].lower()
    is_doc_data = ext in DOC_DATA_EXTS
    allowed_exts = (WIDE_READ_EXTS | DOC_DATA_EXTS) if is_wide_range else (CODE_EXTS | DOC_DATA_EXTS)
    if ext not in allowed_exts:
        return None
    try:
        opts = _options(agent)
        min_bytes = LARGE_DOC_MIN_BYTES if is_doc_data else opts["min_bytes"]
        min_lines = LARGE_DOC_MIN_LINES if is_doc_data else opts["min_lines"]
        size = os.path.getsize(path)
        repeat_entry = _repeat_read_entry(session_id, path)
        repeat = repeat_entry is not None
        if size < min_bytes:
            if not (repeat and size >= REPEAT_READ_MIN_BYTES):
                return None
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            lines = sum(1 for _ in f)
        if lines < min_lines:
            if not ((is_doc_data and size >= LARGE_DOC_HARD_BYTES) or (repeat and lines >= REPEAT_READ_MIN_LINES)):
                return None
        return {
            "path": path,
            "lines": lines,
            "bytes": size,
            "tokens": max(1, size // 4),
            "repeat": bool(repeat),
            "repeat_hash": str((repeat_entry or {}).get("hash") or ""),
            "wide_range": bool(is_wide_range),
        }
    except Exception:
        return None


def _record_bypass(tracker: Optional[Any], session_id: str, kind: str,
                   action: str, facts: Optional[Dict[str, Any]] = None,
                   tool: str = "") -> None:
    blocked = action == "deny"
    tokens = int((facts or {}).get("tokens") or 0) if blocked else 0
    _record(
        tracker, session_id, _EVENT_BYPASS,
        original_tokens=tokens, optimized_tokens=0,
        details={
            "kind": kind,
            "action": action,
            "tool": tool,
            "file": os.path.basename(str((facts or {}).get("path") or "")),
            "lines": int((facts or {}).get("lines") or 0),
            "repeat": bool((facts or {}).get("repeat")),
        },
    )


def _deny_or_advise(tracker: Optional[Any], session_id: str, kind: str,
                    reason: str, facts: Optional[Dict[str, Any]],
                    workspace: str = "", tool: str = "",
                    advisory: str = "") -> Dict[str, Any]:
    mode = enforcement_mode()
    if mode == MODE_OFF:
        return _allow()
    tokens = int((facts or {}).get("tokens") or 0)
    if mode == MODE_ADVISE:
        _record_bypass(tracker, session_id, kind, "advise", facts, tool)
        out = _allow()
        if advisory:
            out["advisory"] = advisory
            out["kind"] = kind
        return out
    denials = _count_denials(tracker, session_id)
    if _should_degrade(tracker, session_id, kind, denials, workspace):
        _record_bypass(tracker, session_id, kind, "degraded", facts, tool)
        out = _allow()
        if advisory:
            out["advisory"] = advisory
            out["kind"] = kind
        return out
    _record_bypass(tracker, session_id, kind, "deny", facts, tool)
    return _verdict("deny", reason, kind, tokens)


def read_verdict(tool_input: Dict[str, Any], cwd: str = "", workspace: str = "",
                 session_id: str = "", tracker: Optional[Any] = None,
                 tool: str = "", agent: str = "") -> Dict[str, Any]:
    facts = read_facts(tool_input, cwd, agent=agent, session_id=session_id)
    if not facts:
        return _allow()
    if not _in_workspace(facts["path"], workspace or cwd):
        return _allow()
    name = os.path.basename(facts["path"])
    repeat = bool(facts.get("repeat"))
    lead = "Repeat Read" if repeat else "Unbounded Read"
    if facts.get("wide_range"):
        max_b = _max_bounded_lines()
        reason = (
            f"[TokenSafe MCP enforcement] Blocked wide read of "
            f"'{name}' ({facts['lines']} lines, ~{facts['tokens']:,} tokens; "
            f"bounded limit is {max_b} lines). Use "
            f"tokensafe:smart_read_file(path='{facts['path']}', symbol='<symbol>') "
            f"or narrow start/end to at most {max_b} lines "
            f"(force_full=true only when the whole body is required)."
        )
    elif repeat:
        _hash = str(facts.get("repeat_hash") or "")
        _restore = (
            f" or restore the earlier copy via run_helper(action='expand', hash='{_hash}')"
            if _hash else ""
        )
        reason = (
            f"[TokenSafe MCP enforcement] Blocked repeat read of '{name}' "
            f"({facts['lines']} lines, ~{facts['tokens']:,} tokens): this session already "
            f"delivered this file. Request a different range or reuse the earlier copy "
            f"(smart_read_file(path='{facts['path']}', force_full=true) only when the full "
            f"body is needed again{_restore})."
        )
    else:
        reason = (
            f"[TokenSafe MCP enforcement] Blocked unbounded read of "
            f"'{name}' ({facts['lines']} lines, "
            f"~{facts['tokens']:,} tokens). Use "
            f"tokensafe:smart_read_file(path='{facts['path']}', symbol='<symbol>') "
            f"to fetch just the slice you need (force_full=true only when the whole body is "
            f"required). Bounded reads with start/end stay allowed."
        )
    advisory = (
        f"[TokenSafe MCP protocol] {lead} of '{name}' ({facts['lines']} lines, "
        f"~{facts['tokens']:,} tokens) bypassed tokensafe:smart_read_file. Use "
        f"smart_read_file(path='{facts['path']}', symbol=...) or a bounded range; "
        f"images/screenshots go through include_image=true."
    )
    if enforcement_mode() != MODE_OFF and not _options(agent).get("redirect_native_read", True):
        # Redirect disabled by config: the bypass is still visible, never blocked.
        _record_bypass(tracker, session_id, "read", "advise", facts, tool)
        out = _allow()
        out["advisory"] = advisory
        out["kind"] = "read"
        return out
    return _deny_or_advise(tracker, session_id, "read", reason, facts,
                           workspace or cwd, tool, advisory=advisory)


def search_verdict(tool_name: str, tool_input: Dict[str, Any] = None,
                   workspace: str = "", session_id: str = "",
                   tracker: Optional[Any] = None) -> Dict[str, Any]:
    raw = str(tool_name or "").strip().lower()
    tail = re.split(r"[:/]+|__", raw)[-1]
    if tail not in _NATIVE_SEARCH_NAMES:
        return _allow()
    if not _options()["deny_native_search"]:
        return _allow()
    reason = (
        "[TokenSafe MCP enforcement] Native search is disabled. Use "
        "tokensafe:scoped_search(query='<pattern>', path='.', scope='code') "
        "(batch queries=[] supported) or repo_map(view='tree'|'graph') for structure."
    )
    return _deny_or_advise(tracker, session_id, "search", reason, None,
                           workspace, str(tool_name or ""))


def _shell_read_requests(argv: List[str], max_bounded: int) -> List[Tuple[str, Optional[int]]]:
    """(file_arg, line_span | None) for each shell read of a file in argv.

    None means the stage prints the file without a known bound (cat, sed -n
    with a wide range, awk). A span <= max_bounded is a bounded read and is
    left alone, the same contract read_facts uses for start_line/end_line.
    """
    name = os.path.basename(argv[0])
    args = argv[1:]
    if name in _SHELL_READ_TOKENS:
        return [(arg, None) for arg in args if not arg.startswith("-")]
    if name in _SHELL_BOUNDED_READ_TOKENS:
        count = 10
        files: List[str] = []
        i = 0
        while i < len(args):
            arg = args[i]
            if arg == "-n" and i + 1 < len(args):
                try:
                    count = int(args[i + 1])
                except (TypeError, ValueError):
                    pass
                i += 2
                continue
            if arg.startswith("-n") and len(arg) > 2:
                try:
                    count = int(arg[2:])
                except (TypeError, ValueError):
                    pass
            elif re.fullmatch(r"-\d+", arg):
                try:
                    count = int(arg[1:])
                except (TypeError, ValueError):
                    pass
            elif not arg.startswith("-"):
                files.append(arg)
            i += 1
        return [(path, count) for path in files]
    if name == "sed":
        has_n = False
        script = None
        files = []
        i = 0
        while i < len(args):
            arg = args[i]
            if arg == "-e" and i + 1 < len(args):
                script = args[i + 1]
                i += 2
                continue
            if arg.startswith("-e") and len(arg) > 2:
                script = arg[2:]
                i += 1
                continue
            if arg.startswith("-") and not arg.startswith("--"):
                if "n" in arg[1:]:
                    has_n = True
                i += 1
                continue
            if arg.startswith("--"):
                i += 1
                continue
            if script is None:
                script = arg
            else:
                files.append(arg)
            i += 1
        span = None
        if has_n and script:
            text = script.strip()
            ranged = re.fullmatch(r"(\d+)\s*,\s*(\d+)\s*p", text)
            single = re.fullmatch(r"(\d+)\s*p", text)
            if ranged:
                start, end = int(ranged.group(1)), int(ranged.group(2))
                span = max(1, end - start + 1)
            elif single:
                span = 1
        return [(path, span) for path in files]
    if name == "awk":
        positional = [arg for arg in args if not arg.startswith("-")]
        # The first positional is the program; any later one is an input file.
        return [(path, None) for path in positional[1:]]
    return []


def shell_read_verdict(command: str, cwd: str = "", workspace: str = "",
                       session_id: str = "", tracker: Optional[Any] = None) -> Dict[str, Any]:
    if not command or not _options()["deny_shell_read"]:
        return _allow()
    try:
        from tokensafe.command_sanitizer import CommandSanitizer
        stages = CommandSanitizer.split_stages(command)
    except Exception:
        return _allow()
    # A pipeline (cat big.py | head) is bounded by the downstream stage; only a
    # lone read stage dumps the whole file into the model's context.
    if not stages or len(stages) != 1:
        return _allow()
    try:
        argv = shlex.split(stages[0][1], posix=(os.name != "nt"))
    except Exception:
        return _allow()
    if not argv:
        return _allow()
    tool_name = os.path.basename(argv[0]).lower()
    # python -c "print(open('src/app.py').read())" bypasses the firewall without
    # naming cat/sed: log the bypass (never deny — the script may do real work).
    if tool_name in _PYTHON_TOKENS and any(a == "-c" or a == "-" for a in argv[1:3]):
        script = argv[argv.index("-c") + 1] if "-c" in argv and argv.index("-c") + 1 < len(argv) else ""
        if script:
            _base = workspace or cwd or os.getcwd()
            for token in re.findall(r"[\w./\\-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|rb|php|cs|swift|kt)", script):
                _abs = os.path.abspath(os.path.join(cwd or os.getcwd(), token))
                if os.path.isfile(_abs) and _in_workspace(_abs, _base):
                    _record(
                        tracker, session_id, _EVENT_SHELL_SCRIPT,
                        details={"tool": tool_name, "file": os.path.basename(_abs),
                                 "tokens_approx": max(1, os.path.getsize(_abs) // 4),
                                 "cmd": command[:120]},
                    )
                    break
        return _allow()
    if tool_name not in _SHELL_READ_TOKENS + _SHELL_BOUNDED_READ_TOKENS + _SHELL_SCRIPT_READ_TOKENS:
        return _allow()
    max_bounded = _max_bounded_lines()
    for arg, span in _shell_read_requests(argv, max_bounded):
        path = os.path.abspath(os.path.join(cwd or os.getcwd(), arg))
        if not os.path.isfile(path):
            continue
        if os.path.splitext(path)[1].lower() not in CODE_EXTS:
            continue
        if span is not None and span <= max_bounded:
            # Bounded reads stay allowed, but they are still code read outside
            # smart_read_file: record the volume so the panel can show the bypass
            # rate instead of it being invisible.
            _record(
                tracker, session_id, _EVENT_SHELL_BOUNDED,
                details={"tool": tool_name, "file": os.path.basename(path), "span": span,
                         "tokens_approx": max(1, os.path.getsize(path) // 4)},
            )
            continue
        read_input: Dict[str, Any] = {"Path": path}
        if span is not None:
            read_input["limit"] = span
        facts = read_facts(read_input, cwd)
        if not facts or not _in_workspace(path, workspace or cwd):
            continue
        if span is not None:
            hint = f"start_line=1, end_line={min(span, max_bounded)}"
        else:
            hint = "symbol='<symbol>'"
        reason = (
            f"[TokenSafe MCP enforcement] Blocked '{tool_name} "
            f"{os.path.basename(path)}' ({facts['lines']} lines, ~{facts['tokens']:,} tokens). "
            f"Use tokensafe:smart_read_file(path='{path}', {hint}); a shell read of a "
            f"large code file bypasses the context firewall."
        )
        return _deny_or_advise(tracker, session_id, "shell", reason, facts,
                               workspace or cwd, argv[0])
    return _allow()


def multi_edit_verdict(tool_name: str, tool_input: Dict[str, Any] = None,
                       workspace: str = "", session_id: str = "",
                       tracker: Optional[Any] = None) -> Dict[str, Any]:
    raw = str(tool_name or "").strip().lower()
    tail = re.split(r"[:/]+|__", raw)[-1]
    if tail not in _MULTI_FILE_EDIT_NAMES:
        return _allow()
    if not _options()["deny_multi_file_edit"]:
        return _allow()
    reason = (
        "[TokenSafe MCP enforcement] Multi-file raw edit blocked. Use "
        "tokensafe:apply_edits(edits=[{path, hunks:[{target, replacement}]}]) — it applies "
        "every file in ONE call, reports relocations, and runs the project tests in the same call."
    )
    return _deny_or_advise(tracker, session_id, "edit", reason, None,
                           workspace, str(tool_name or ""))


def _native_edit_ready_payload(payload: Dict[str, Any], path: str) -> str:
    """A ready apply_edits call built from the native Edit fields just sent.

    ZCode batches several native Edit calls in one message and every denial
    cost a round-trip; re-shaping the same fields removes the guesswork.
    """
    old = payload.get("old_string")
    new = payload.get("new_string")
    if not (isinstance(old, str) and isinstance(new, str)):
        return ""
    if len(old) + len(new) > 1500:
        return (
            " The call you sent maps 1:1: apply_edits(edits=[{path: <file_path>, "
            "hunks: [{target: <old_string as array of lines>, "
            "replacement: <new_string as array of lines>}]}])."
        )
    hunk: Dict[str, Any] = {
        "target": old.split("\n"),
        "replacement": new.split("\n"),
    }
    if payload.get("replace_all"):
        hunk["replace_all"] = True
    ready = [{"path": path or "<file_path>", "hunks": [hunk]}]
    return " Ready payload (call apply_edits with): edits=" + json.dumps(ready, ensure_ascii=False)


_EDIT_FALLBACK_FILENAME = "edit_fallback.json"
_EDIT_FALLBACK_TTL_S = 120.0
_EDIT_FALLBACK_THRESHOLD = 2


def _edit_fallback_path() -> str:
    from tokensafe.paths import resolve_data_dir
    return os.path.join(resolve_data_dir(), _EDIT_FALLBACK_FILENAME)


def _load_edit_fallback(path: str, now: float) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return {}
        return {
            k: v for k, v in data.items()
            if isinstance(v, dict) and (now - float(v.get("ts") or 0.0)) <= _EDIT_FALLBACK_TTL_S
        }
    except (OSError, ValueError, TypeError):
        return {}


def _save_edit_fallback(path: str, data: Dict[str, Any]) -> None:
    try:
        from tokensafe.atomic_io import write_text_atomic
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        write_text_atomic(path, json.dumps(data), fsync=False)
    except Exception:
        pass


def record_apply_edit_json_parse_fail(abs_path: str) -> int:
    """Count consecutive json_parse drops in apply_edits for one file (120s TTL)."""
    if not abs_path:
        return 0
    now = time.time()
    key = os.path.realpath(abs_path)
    fb_path = _edit_fallback_path()
    data = _load_edit_fallback(fb_path, now)
    prev = data.get(key) if isinstance(data.get(key), dict) else {}
    count = int(prev.get("count") or 0) + 1
    data[key] = {"count": count, "ts": now}
    _save_edit_fallback(fb_path, data)
    return count


def clear_apply_edit_json_parse_fail(abs_path: str) -> None:
    """Clear the native edit fallback marker once apply_edits succeeds for a file."""
    if not abs_path:
        return
    now = time.time()
    key = os.path.realpath(abs_path)
    fb_path = _edit_fallback_path()
    data = _load_edit_fallback(fb_path, now)
    if key in data:
        data.pop(key, None)
        _save_edit_fallback(fb_path, data)


def allow_native_edit_fallback(abs_path: str) -> bool:
    """True when apply_edits dropped hunks with json_parse >=2x in the last 120s."""
    if not abs_path:
        return False
    now = time.time()
    key = os.path.realpath(abs_path)
    data = _load_edit_fallback(_edit_fallback_path(), now)
    entry = data.get(key)
    return isinstance(entry, dict) and int(entry.get("count") or 0) >= _EDIT_FALLBACK_THRESHOLD


def native_edit_verdict(tool_name: str, tool_input: Dict[str, Any] = None,
                        workspace: str = "", session_id: str = "",
                        tracker: Optional[Any] = None) -> Dict[str, Any]:
    """Native Edit family redirected to tokensafe:apply_edits in strict mode.

    One editing path keeps every edit reportable and verified: apply_edits
    applies the hunks and runs the project's tests in the same call. A file
    outside the active workspace stays allowed — the redirect is about the
    project's code, not about the host's own files.
    """
    raw = str(tool_name or "").strip()
    if not raw or is_tokensafe_mcp_tool(raw):
        return _allow()
    tail = re.split(r"[:/]+|__", raw.lower())[-1].strip()
    if tail not in _NATIVE_EDIT_NAMES:
        return _allow()
    if not _options()["deny_native_edit"]:
        return _allow()
    if enforcement_mode() != MODE_DENY:
        # Strict-only: advising on every native Edit would spam default-mode
        # sessions; the shipped rule already names apply_edits for editing.
        return _allow()
    payload = tool_input if isinstance(tool_input, dict) else {}
    path = ""
    for key in ("file_path", "Path", "path", "FilePath", "TargetFile", "notebook_path"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            path = val.strip()
            break
    if path:
        abs_edit_path = os.path.abspath(os.path.join(workspace or os.getcwd(), path))
        if not _in_workspace(abs_edit_path, workspace):
            return _allow()
        if allow_native_edit_fallback(abs_edit_path):
            return _allow()
    reason = (
        "[TokenSafe MCP enforcement] Native edit blocked. Use "
        "tokensafe:apply_edits(edits=[{path, hunks:[{target, replacement}]}]) or "
        "tokensafe:edit_file — the same hunk applies there and the project's tests "
        "run in the same call. Do not retry Edit file by file: collect every file of "
        "this turn into ONE apply_edits call (a top-level `path` shorthand fills "
        "edits[i].path)."
    ) + _native_edit_ready_payload(payload, path)
    advisory = (
        "[TokenSafe MCP protocol] Native Edit auto-redirect: in strict mode a workspace "
        "edit is routed to tokensafe:apply_edits — pass the same hunks as "
        "apply_edits(edits=[{path, hunks:[{target, replacement}]}]) so the change is "
        "verified and the project's tests run in the same call."
    )
    return _deny_or_advise(tracker, session_id, "edit", reason, None, workspace, raw,
                           advisory=advisory)


_NATIVE_WRITE_NAMES = frozenset({"write", "write_file", "write_to_file", "create_file"})


def native_write_verdict(tool_name: str, tool_input: Dict[str, Any] = None,
                         workspace: str = "", session_id: str = "",
                         tracker: Optional[Any] = None) -> Dict[str, Any]:
    """Whole-file native write over an existing code file redirected to apply_edits.

    Antigravity built sessions call `write_file(Path, Content, Overwrite=true)`
    5 485 times while every TokenSafe MCP tool together saw 1 241 calls: a
    wholesale overwrite hides the diff, has no hunk anchor to verify and runs
    no project tests. Creating a NEW file (no anchor to verify) and non-code
    files (docs, data, configs) stay allowed. Strict-only, like the native
    edit redirect: advising on every overwrite would spam default-mode sessions.
    """
    raw = str(tool_name or "").strip()
    if not raw or is_tokensafe_mcp_tool(raw):
        return _allow()
    tail = re.split(r"[:/]+|__", raw.lower())[-1].strip()
    if tail not in _NATIVE_WRITE_NAMES:
        return _allow()
    if not _options()["deny_native_edit"]:
        return _allow()
    payload = tool_input if isinstance(tool_input, dict) else {}
    raw_path = ""
    for key in ("file_path", "Path", "path", "FilePath", "TargetFile"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            raw_path = val.strip()
            break
    if not raw_path:
        return _allow()
    path = os.path.abspath(os.path.join(workspace or os.getcwd(), raw_path))
    if not _in_workspace(path, workspace):
        return _allow()
    if os.path.splitext(path)[1].lower() not in CODE_EXTS:
        return _allow()
    if not os.path.isfile(path):
        return _allow()
    if enforcement_mode() != MODE_DENY:
        return _allow()
    reason = (
        "[TokenSafe MCP enforcement] Whole-file write to an existing code file blocked. Use "
        "tokensafe:apply_edits(edits=[{path, hunks:[{target, replacement}]}]) — the same "
        "change as hunks stays diffable, is verified and runs the project's tests in the "
        "same call. A brand-new file is still allowed through write_file."
    )
    return _deny_or_advise(tracker, session_id, "write", reason, None, workspace, raw)


def note_mcp_tool_used(tool_name: str, session_id: str = "",
                       tracker: Optional[Any] = None, agent: str = "") -> None:
    tool = normalize_mcp_tool(tool_name)
    if not tool:
        return
    _record(tracker, session_id, _EVENT_MCP_USED,
            details={"tool": tool, "agent": agent})


def _reminder_text_for(bypass: Dict[str, Any]) -> str:
    """Write/Edit bypasses get the apply_edits instruction, the rest the read/search one."""
    details = bypass.get("details") if isinstance(bypass.get("details"), dict) else {}
    kind = str(details.get("kind") or "").strip().lower()
    action = str(details.get("action") or "").strip().lower()
    tool = str(details.get("tool") or "").strip().lower()
    tail = re.split(r"[:/]+|__", tool)[-1].strip() if tool else ""
    if kind in ("edit", "write") or tail in _NATIVE_EDIT_NAMES or tail in _NATIVE_WRITE_NAMES:
        if action == "deny":
            return BLOCKED_WRITE_REMINDER_TEXT
        return WRITE_REMINDER_TEXT
    return REMINDER_TEXT


_EDIT_MCP_TOOLS = frozenset({"apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol"})
_READ_MCP_TOOLS = frozenset({"smart_read_file", "scoped_search", "repo_map", "oumv"})


def protocol_reminder(tracker: Optional[Any], session_id: str) -> str:
    """One compact reminder per new bypass; empty when already reminded or resolved."""
    tr = _tracker(tracker)
    if tr is None or not session_id:
        return ""
    try:
        latest = tr.get_last_events(session_id, [_EVENT_BYPASS, "PROTOCOL_REMINDER", _EVENT_DEGRADED, _EVENT_MCP_USED])
        bypass = latest.get(_EVENT_BYPASS)
        if not bypass:
            return ""
        remind = latest.get("PROTOCOL_REMINDER") or {}
        details = remind.get("details") if isinstance(remind.get("details"), dict) else {}
        reminded_id = int(details.get("bypass_id", 0) or 0)
        try:
            existing_guard_id = int(details.get("guard_id", 0) or 0)
        except (TypeError, ValueError):
            existing_guard_id = 0
        bypass_id = int(bypass.get("id", 0) or 0)
        if bypass_id <= reminded_id:
            return ""
        def _rem_details(**extra: Any) -> Dict[str, Any]:
            out: Dict[str, Any] = {"bypass_id": bypass_id}
            if existing_guard_id > 0:
                out["guard_id"] = existing_guard_id
            out.update(extra)
            return out
        b_details = bypass.get("details") if isinstance(bypass.get("details"), dict) else {}
        b_kind = str(b_details.get("kind") or "").strip().lower()
        # Clear stale reminders immediately once the agent already switched to
        # the matching TokenSafe MCP tool after the blocked/bypassed call.
        mcp_used = latest.get(_EVENT_MCP_USED) or {}
        mcp_used_id = int(mcp_used.get("id", 0) or 0)
        is_edit_bypass = b_kind in ("edit", "write")
        resolved = False
        if mcp_used_id > bypass_id:
            used_tool = str((mcp_used.get("details") or {}).get("tool") or "").strip().lower()
            resolved = (used_tool in _EDIT_MCP_TOOLS) if is_edit_bypass else (used_tool in _READ_MCP_TOOLS)
        if not resolved and is_edit_bypass:
            try:
                _last_be = tr.get_last_event(session_id, "BATCH_EDIT") or {}
                if int(_last_be.get("id") or 0) > bypass_id:
                    resolved = True
            except Exception:
                pass
        if resolved:
            tr.record_event(
                session_id=session_id,
                event_type="PROTOCOL_REMINDER",
                original_tokens=0,
                optimized_tokens=0,
                details=_rem_details(suppressed="resolved_by_mcp"),
            )
            return ""
        # Do not scold the agent for falling back to native read right after
        # TokenSafe itself degraded/failed in the same session window.
        degraded = latest.get(_EVENT_DEGRADED) or {}
        degraded_id = int(degraded.get("id", 0) or 0)
        if degraded_id and 0 < bypass_id - degraded_id <= 12:
            if b_kind not in ("edit", "write"):
                return ""
        tr.record_event(
            session_id=session_id,
            event_type="PROTOCOL_REMINDER",
            original_tokens=0,
            optimized_tokens=0,
            details=_rem_details(),
        )
        return _reminder_text_for(bypass)
    except Exception:
        return ""


_EVENT_FOOTER_MISSING = "FOOTER_MISSING"
_EVENT_FOOTER_PRINTED = "FOOTER_PRINTED"
_EVENT_FOOTER_REMINDER = "FOOTER_REMINDER"

FOOTER_REMINDER_TEXT = (
    "[TokenSafe footer] The previous turn used {tools} TokenSafe MCP tool(s) but printed no footer. "
    "Every TokenSafe tool result already carries the ⚡ **TokenSafe** line at its end — quote the one "
    "from the last result you saw (or call session_context(action='turn') for the JSON) at the end "
    "of every tool-using turn; never print 'MCP not attached' unless session_context is absent from "
    "your tool list. Print only that ⚡ line itself: no hashes, no ledger or cache hash references, "
    "no tool-call syntax, no explanation around it."
)

# The two failures need different instructions: calling session_context does
# not print anything, and a model told "you did not call it" calls it again and
# still ends the turn without a footer. The user only ever sees the printed line
# (2026-12-13: the tool was called and the reminder still blamed the call).
FOOTER_UNPRINTED_TEXT = (
    "[TokenSafe footer] The previous turn used {tools} TokenSafe MCP tool(s) but did not print "
    "the footer it already had (it arrives with every TokenSafe tool result, and "
    "session_context(action='turn') returns it too), so the user saw no numbers. End every "
    "tool-using turn by quoting the latest ⚡ **TokenSafe** line verbatim; never print 'MCP not "
    "attached' unless session_context is absent from your tool list. Print only that ⚡ line "
    "itself: no hashes, no ledger or cache hash references, no tool-call syntax, no explanation "
    "around it."
)

# Third failure (2026-12-17): the host prepends its own turn-footer reminder
# line to the prompt and the model pasted that line as the footer. Telling it
# "you printed no footer" would hide the real mistake, which is which text is
# the ⚡ line.
FOOTER_PLACEHOLDER_TEXT = (
    "[TokenSafe footer] The previous turn used {tools} TokenSafe MCP tool(s) and printed the "
    "host's reminder line (\"[TokenSafe Turn Footer — append verbatim] tokensafe.turn | ... | "
    "hook unavailable | recommend: session_context(action='turn')\") instead of a footer: that "
    "line is an instruction to quote the ⚡ line, not the line itself. Take the footer from the "
    "`footer` field of session_context(action='turn') (or the last ⚡ **TokenSafe** line in a "
    "tool result) and end every tool-using turn with it; never print 'MCP not attached' unless "
    "session_context is absent from your tool list. Print only that ⚡ line itself: no hashes, "
    "no ledger or cache hash references, no tool-call syntax, no explanation around it."
)

_FOOTER_MARK = "⚡ **TokenSafe**"

# Markers of the host's turn-footer reminder line (ZCode prepends it to the
# prompt: "[TokenSafe Turn Footer — append verbatim] tokensafe.turn |
# turn_saved: yes | tokens: N/A (hook unavailable) | ... | recommend:
# session_context(action='turn')"). That line is an instruction to quote the
# footer, not a footer: a model that pasted it printed the one thing that is
# not the ⚡ line, and the user saw no numbers (2026-12-17).
_FOOTER_PLACEHOLDER_MARKS = (
    "[TokenSafe Turn Footer",
    "tokensafe.turn",
    "recommend: session_context(",
)


def _is_footer_placeholder(text: str) -> bool:
    """True when the text carries the host's reminder line instead of a footer."""
    low = str(text or "").lower()
    return any(mark.lower() in low for mark in _FOOTER_PLACEHOLDER_MARKS)


def _assistant_text_of_record(record: Dict[str, Any]) -> str:
    """The assistant text of one transcript record, in either host's shape.

    Antigravity writes `type`/`role` plus a string `content`. Claude Code and
    the hosts that copy it write `type: "assistant"` with
    `message: {role, content: [blocks]}`; only `text` blocks count, because
    thinking is never printed and "was the footer printed?" must not count it.
    """
    kind = str(record.get("type") or "")
    role = str(record.get("role") or record.get("source") or "")
    content: Any = record.get("content")
    message = record.get("message")
    if isinstance(message, dict):
        role = str(message.get("role") or role)
        content = message.get("content")
    if isinstance(content, str):
        if kind == "PLANNER_RESPONSE" or role in ("assistant", "MODEL"):
            return content
        return ""
    if isinstance(content, list) and (role in ("assistant", "MODEL") or kind == "assistant"):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if str(block.get("type") or "") not in ("text", ""):
                continue
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text)
        return "\n".join(parts)
    return ""


def last_assistant_text(conversation_id: str, transcript_path: str = "") -> str:
    """Best-effort text of the final assistant message for a conversation.

    Antigravity writes PLANNER_RESPONSE.content (and, in some versions,
    role=assistant content) to its JSONL transcript. The Stop hook has no
    reliable final-message field, so the transcript is the authority for
    "was the footer actually printed?" — a FOOTER_SERVED marker only proves
    the tool returned it.
    """
    path = str(transcript_path or "")
    if not path:
        try:
            from tokensafe.transcript_recall import lookup_session
            info = lookup_session(conversation_id) or {}
            path = str(info.get("path") or "")
        except Exception:
            path = ""
    if not path or not os.path.exists(path):
        return ""
    last = ""
    _tail_bytes = 262144
    try:
        file_size = os.path.getsize(path)
        with open(path, "rb") as handle:
            if file_size > _tail_bytes:
                handle.seek(-_tail_bytes, os.SEEK_END)
                raw = handle.read()
                nl = raw.find(b"\n")
                if nl >= 0:
                    raw = raw[nl + 1:]
            else:
                raw = handle.read()
        for line in raw.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            text = _assistant_text_of_record(record)
            if text.strip():
                last = text
    except OSError:
        return ""
    return last


def audit_footer(tracker: Optional[Any], conversation_id: str,
                 final_text: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Record FOOTER_MISSING when the turn's final answer lacks the footer.

    `final_text` is authoritative: a model that called session_context but did
    not print the returned footer still missed it. Without the text (CLI/direct
    callers) the legacy `FOOTER_SERVED` marker is the only available signal.
    One row per turn id, so a multi-step turn cannot produce 100 duplicates.
    """
    tr = _tracker(tracker)
    if tr is None or not conversation_id:
        return None
    try:
        audit = tr.get_footer_audit(conversation_id)
        if not audit or audit.get("turn_id") is None:
            return None
        if int(audit.get("token_tools") or 0) <= 0:
            return None
        if final_text is not None:
            if not str(final_text).strip():
                return None
            if re.search(r"(?m)^\s*(?:[-*•>]\s*)?⚡\s*\*\*TokenSafe\*\*\s*:", str(final_text)):
                # Printed is a different fact from served: the tool returning a
                # footer proves nothing about it reaching the user, so the audit
                # records the printed case as its own once-per-turn event.
                printed = tr.get_last_event(conversation_id, _EVENT_FOOTER_PRINTED)
                pdetails = printed.get("details") if isinstance(printed, dict) else {}
                same_turn = (
                    isinstance(pdetails, dict)
                    and int(pdetails.get("turn_id") or 0) == int(audit["turn_id"])
                )
                if not same_turn:
                    _record(tr, conversation_id, _EVENT_FOOTER_PRINTED, details={
                        "turn_id": int(audit["turn_id"]),
                        "token_tools": int(audit["token_tools"]),
                    })
                return None
        elif int(audit.get("footer_served") or 0) > 0:
            return None
        else:
            # Stop-hook boundary: a turn whose footer was already verified as
            # printed (the Stop audit runs with the final text) must not be
            # re-audited as missing at the next prompt boundary, which has no
            # text and would only see a served-but-unprinted footer.
            printed = tr.get_last_event(conversation_id, _EVENT_FOOTER_PRINTED)
            pdetails = printed.get("details") if isinstance(printed, dict) else {}
            if (isinstance(pdetails, dict)
                    and int(pdetails.get("turn_id") or 0) == int(audit["turn_id"])):
                return None
        missing = tr.get_last_event(conversation_id, _EVENT_FOOTER_MISSING)
        if isinstance(missing, dict):
            mdetails = missing.get("details") if isinstance(missing.get("details"), dict) else {}
            if int(mdetails.get("turn_id") or 0) == int(audit["turn_id"]):
                return None
        details = {
            "turn_id": int(audit["turn_id"]),
            "token_tools": int(audit.get("token_tools") or 0),
            "mcp_tool_uses": int(audit.get("mcp_tool_uses") or 0),
            "tool_calls": int(audit.get("tool_calls") or 0),
            "footer_served": int(audit.get("footer_served") or 0),
            "text_available": final_text is not None,
            "placeholder": _is_footer_placeholder(final_text or ""),
        }
        _record(tr, conversation_id, _EVENT_FOOTER_MISSING, details=details)
        return details
    except Exception:
        return None


_EVENT_TURN_STEP = "TURN_STEP"
_EVENT_TURN_STEP_REMINDER = "TURN_STEP_REMINDER"
def _safe_positive_int(raw: Any, default: int = 30) -> int:
    try:
        val = int(str(raw).strip()) if raw is not None else default
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


TURN_STEP_REMINDER_EVERY = _safe_positive_int(os.environ.get("TOKENSAFE_TURN_STEP_REMINDER_EVERY"), 30)
TURN_STEP_REMINDER_TEXT = (
    "[TokenSafe footer] {steps} tool calls in this turn without a turn boundary{mix}: when the work is done, "
    "call session_context(action='turn') and quote the ⚡ **TokenSafe** line from its footer field; "
    "the host's reminder prefix (tokensafe.turn | hook unavailable | recommend: ...) is an instruction, "
    "not a footer. If a single prompt is still growing, call session_context(action='compact', "
    "transcript_path='<transcript>') to fold earlier steps first."
)


def turn_step_reminder(tracker: Optional[Any], session_id: str, tool: str = "", every: int = 0) -> str:
    """Every N tool calls without a user turn, one in-band footer/compact reminder.

    A single long prompt never fires UserPromptSubmit or Stop, so a ZCode/Claude
    loop could run dozens of steps with no turn boundary: nothing told it to
    print the savings footer afterwards or to compact. Each PreToolUse call
    records a zero-value TURN_STEP row; every `every` steps since the turn start
    (or the previous reminder) one compact note rides the next PreToolUse.
    """
    tr = _tracker(tracker)
    if tr is None or not session_id:
        return ""
    every = _safe_positive_int(every, 0) or _safe_positive_int(TURN_STEP_REMINDER_EVERY, 30)
    try:
        tr.record_event(
            session_id=session_id,
            event_type=_EVENT_TURN_STEP,
            original_tokens=0,
            optimized_tokens=0,
            details={"tool": str(tool or "")[:80]},
        )
        remind = tr.get_last_event(session_id, _EVENT_TURN_STEP_REMINDER) or {}
        turn_start = tr.get_last_event(session_id, "TURN_START") or {}
        since_id = max(int(remind.get("id") or 0), int(turn_start.get("id") or 0))
        steps = tr.count_events_after(session_id, _EVENT_TURN_STEP, since_id)
        if steps < every:
            return ""
        tr.record_event(
            session_id=session_id,
            event_type=_EVENT_TURN_STEP_REMINDER,
            original_tokens=0,
            optimized_tokens=0,
            details={"steps": steps},
        )
        mix = ""
        try:
            pairs = tr.get_turn_step_mix(session_id, since_id, top=3)
            if pairs:
                mix = " (checkpoint since last boundary: " + ", ".join(
                    f"{name} {n}" for name, n in pairs) + ")"
        except Exception:
            mix = ""
        return TURN_STEP_REMINDER_TEXT.format(steps=steps, mix=mix)
    except Exception:
        return ""


def footer_reminder(tracker: Optional[Any], session_id: str) -> str:
    """One compact reminder per missing footer; empty when already reminded."""
    tr = _tracker(tracker)
    if tr is None or not session_id:
        return ""
    try:
        latest = tr.get_last_events(session_id, [_EVENT_FOOTER_MISSING, _EVENT_FOOTER_REMINDER])
        missing = latest.get(_EVENT_FOOTER_MISSING)
        if not isinstance(missing, dict):
            return ""
        details = missing.get("details") if isinstance(missing.get("details"), dict) else {}
        missing_turn = int(details.get("turn_id") or 0)
        missing_id = int(missing.get("id") or 0)
        remind = latest.get(_EVENT_FOOTER_REMINDER) or {}
        rdetails = remind.get("details") if isinstance(remind.get("details"), dict) else {}
        if missing_turn:
            if missing_turn <= int(rdetails.get("turn_id") or 0):
                return ""
        elif missing_id and missing_id <= int(rdetails.get("missing_id") or 0):
            # No turn id: key the one-shot on the FOOTER_MISSING row itself so
            # the same missing footer cannot be reminded on every prompt.
            return ""
        tr.record_event(
            session_id=session_id,
            event_type=_EVENT_FOOTER_REMINDER,
            original_tokens=0,
            optimized_tokens=0,
            details={"turn_id": missing_turn, "missing_id": missing_id},
        )
        if details.get("placeholder"):
            text = FOOTER_PLACEHOLDER_TEXT
        elif int(details.get("footer_served") or 0) > 0:
            text = FOOTER_UNPRINTED_TEXT
        else:
            text = FOOTER_REMINDER_TEXT
        return text.format(tools=int(details.get("token_tools") or 0))
    except Exception:
        return ""

def audit_session(tracker: Optional[Any], session_id: str, workspace: str = "") -> Optional[Dict[str, Any]]:
    """Returns a summary when code work bypassed TokenSafe MCP entirely."""
    tr = _tracker(tracker)
    if tr is None or not session_id:
        return None
    try:
        bypasses = _count(tr, session_id, _EVENT_BYPASS)
        if bypasses <= 0:
            return None
        mcp_used = _count(tr, session_id, _EVENT_MCP_USED)
        first_ts = session_start_epoch(session_id, tr)
        if mcp_used > 0:
            return None
        # first_ts == 0 means no SessionStart marker and no event timestamp:
        # mcp_alive_since(0) compares marker mtime >= 0 and always passes, so
        # skip the liveness check entirely instead of suppressing the audit.
        if first_ts > 0 and mcp_alive_since(first_ts, workspace):
            return None
        details = {"bypasses": bypasses, "mcp_calls": 0, "mode": enforcement_mode()}
        tr.record_event(
            session_id=session_id,
            event_type=_EVENT_AUDIT,
            original_tokens=0,
            optimized_tokens=0,
            details=details,
        )
        return details
    except Exception:
        return None


def _session_marker_path(session_id: str) -> str:
    return os.path.join(
        _data_dir(), f".mcp_session_{_sha16(session_id or 'default_session')}"
    )


def _rotate_log_if_large(path: str, max_bytes: int = 2 * 1024 * 1024) -> None:
    """Keeps one `.old` backup when a TokenSafe runtime log exceeds max_bytes."""
    try:
        if os.path.isfile(path) and os.path.getsize(path) > max_bytes:
            os.replace(path, f"{path}.old")
    except OSError:
        pass


def _gc_session_markers(max_age_sec: float = 3 * 86400) -> None:
    try:
        now = time.time()
        ddir = _data_dir()
        for name in os.listdir(ddir):
            if not (name.startswith(".mcp_session_") or ".tmp." in name):
                continue
            path = os.path.join(ddir, name)
            try:
                ttl = 3600 if ".tmp." in name else max_age_sec
                if now - os.path.getmtime(path) > ttl:
                    os.unlink(path)
            except OSError:
                pass
        for log_name in ("mcp.log", "proxy.log"):
            _rotate_log_if_large(os.path.join(ddir, log_name))
    except Exception as _ts_exc:
        _ts_record_swallowed('protocol_enforcement', _ts_exc)


def note_session_start(session_id: str, workspace: str = "",
                       agent: str = "", tracker: Optional[Any] = None) -> None:
    """Writes the session start timestamp used by the Stop audit.

    A marker file, not a metrics event: bookkeeping rows would inflate the
    cumulative banner's step count (every event counts as a step).
    """
    try:
        from tokensafe.atomic_io import write_text_atomic
        _gc_session_markers()
        write_text_atomic(
            _session_marker_path(session_id),
            json.dumps({
                "ts": time.time(),
                "agent": agent,
                "workspace": os.path.basename(workspace or ""),
                "mode": enforcement_mode(),
            }),
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('protocol_enforcement', _ts_exc)


def session_start_epoch(session_id: str, tracker: Optional[Any] = None) -> float:
    try:
        with open(_session_marker_path(session_id), "r", encoding="utf-8") as f:
            data = json.load(f)
        return float(data.get("ts") or 0)
    except Exception:
        return _first_event_epoch(tracker, session_id)


def session_mode_line() -> str:
    """One-line SessionStart directive; only strict mode earns the extra tokens."""
    if enforcement_mode() != MODE_DENY:
        return ""
    return (
        "[TokenSafe MCP enforcement: deny] Unbounded raw reads of large code files, "
        "native grep, shell cat/less of large code files, and multi-file raw edits are "
        "blocked; use smart_read_file / scoped_search / apply_edits / oumv."
    )


def _audit_note_path(workspace: str) -> str:
    ws = _real_workspace(workspace)
    suffix = _sha16(ws) if ws else "global"
    return os.path.join(_data_dir(), f".mcp_audit_{suffix}")


def write_audit_note(workspace: str, summary: Dict[str, Any]) -> None:
    try:
        from tokensafe.atomic_io import write_text_atomic
        write_text_atomic(_audit_note_path(workspace), json.dumps(summary, ensure_ascii=False))
    except Exception as _ts_exc:
        _ts_record_swallowed('protocol_enforcement', _ts_exc)


def consume_audit_note(workspace: str) -> str:
    """One-shot user-facing line for the next SessionStart."""
    path = _audit_note_path(workspace)
    try:
        if not os.path.isfile(path):
            return ""
        with open(path, "r", encoding="utf-8") as f:
            summary = json.load(f)
        os.unlink(path)
        if not isinstance(summary, dict):
            return ""
        bypasses = int(summary.get("bypasses") or 0)
        if bypasses <= 0:
            return ""
        return (
            f"⚡ **TokenSafe**: previous session recorded {bypasses} raw code-inspection "
            "bypass(es) and no TokenSafe MCP calls. Run `tokensafe stats` for details."
        )
    except Exception:
        return ""


def _pending_advisories_path() -> str:
    from tokensafe.paths import resolve_data_dir
    return os.path.join(resolve_data_dir(), "pending_advisories.json")


def queue_pending_advisory(session_id: str, note: str, ttl_s: float = 600.0) -> None:
    """Queue a concise one-shot advisory for the next PreInvocation hook.

    Antigravity ignores ``reason`` on PreToolUse ``decision: "allow"`` responses,
    so non-blocking optimization nudges (repeated native edits, duplicate PNG
    reads, large full-file rewrites) must ride the next PreInvocation
    ``injectSteps`` payload to reach the model.
    """
    sid = str(session_id or "").strip()
    msg = " ".join(str(note or "").split()).strip()[:200]
    if not sid or not msg:
        return
    try:
        import time as _time
        from contextlib import ExitStack
        from tokensafe.atomic_io import write_text_atomic
        from tokensafe.bounded_flock import lock_file as _lf_lock, unlock_file as _lf_unlock

        path = _pending_advisories_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        now = _time.time()
        with ExitStack() as stack:
            lock_fh = stack.enter_context(open(path + ".lock", "a+b"))
            lk = _lf_lock(lock_fh, 1.0)
            if lk:
                stack.callback(_lf_unlock, lock_fh, lk)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    store = json.load(fh)
                if not isinstance(store, dict):
                    store = {}
            except (OSError, ValueError):
                store = {}
            fresh_store: Dict[str, Any] = {}
            for k, items in list(store.items())[-64:]:
                if not isinstance(items, list):
                    continue
                kept = [
                    it for it in items
                    if isinstance(it, dict) and (now - float(it.get("ts") or 0.0)) <= ttl_s
                ][-10:]
                if kept:
                    fresh_store[str(k)] = kept
            cur = fresh_store.get(sid, [])
            if not any(it.get("note") == msg for it in cur):
                cur.append({"note": msg, "ts": round(now, 3)})
                fresh_store[sid] = cur[-10:]
            write_text_atomic(path, json.dumps(fresh_store, ensure_ascii=False), fsync=False)
    except Exception as _ts_exc:
        _ts_record_swallowed("protocol_enforcement", _ts_exc)


def drain_pending_advisories(session_id: str, max_items: int = 3, ttl_s: float = 600.0) -> List[str]:
    """Pop and return up to ``max_items`` fresh one-shot advisories for ``session_id``."""
    sid = str(session_id or "").strip()
    if not sid:
        return []
    path = _pending_advisories_path()
    if not os.path.isfile(path):
        return []
    try:
        import time as _time
        from contextlib import ExitStack
        from tokensafe.atomic_io import write_text_atomic
        from tokensafe.bounded_flock import lock_file as _lf_lock, unlock_file as _lf_unlock

        now = _time.time()
        with ExitStack() as stack:
            lock_fh = stack.enter_context(open(path + ".lock", "a+b"))
            lk = _lf_lock(lock_fh, 1.0)
            if lk:
                stack.callback(_lf_unlock, lock_fh, lk)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    store = json.load(fh)
                if not isinstance(store, dict):
                    return []
            except (OSError, ValueError):
                return []
            items = store.pop(sid, None)
            if not items:
                return []
            valid = [
                str(it.get("note") or "")
                for it in items
                if isinstance(it, dict) and (now - float(it.get("ts") or 0.0)) <= ttl_s and it.get("note")
            ]
            if store:
                write_text_atomic(path, json.dumps(store, ensure_ascii=False), fsync=False)
            else:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            return valid[-max_items:]
    except Exception:
        return []
