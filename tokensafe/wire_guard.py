"""Wire guard: the proxy-side safety net for sessions that run without hooks.

Subagents (and any host that skips hooks) reach the model through the proxy
only: no pre_tool_use sees their commands, no post_tool_use sees their tool
results. The wire guard closes that gap at the one place every request and
response passes through:

* request  — injected text inside tool_result payloads is wrapped in the
  untrusted-content frame (content_screen), and a canary token anywhere in the
  tool arguments or results blocks the request with a refusal that echoes it.
* response — a generated shell command is screened with the SAME
  screen_command() the hooks use, and a generated file write with
  TokenSafeGuard.inspect_file_write(); a blocked call is replaced by a refusal
  text block so the client never executes it.

Mode: TOKENSAFE_WIRE_GUARD=auto (default; hookless sessions only),
all (every session), off.
"""

import json
import os
import shlex
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from tokensafe import content_screen


DEFAULT_WINDOW_MINUTES = 30

# Event types the hooks write. Any of them for the session inside the window
# means hooks are alive and the wire guard stays out of the way in auto mode.
HOOK_EVENT_TYPES = frozenset({
    "LOOP_GUARD", "STALE_EDIT_ASK", "READ_DEDUPE", "IMAGE_DOWNSCALE",
    "LOCKFILE_SUMMARY", "AST_SKELETON", "TOOL_READ", "GRAPH_SKELETON",
    "COMMAND_FILTER", "COMMAND_REPAIR", "HOST_TOOL_CALL", "TOOL_OUTPUT_COMPACT",
    "FOLD_AT_REST", "HISTORY_FOLD", "ANTI_STUCK_INJECTED", "PROTOCOL_REMINDER",
    "NOTIFICATION_TURN", "TURN_SUPERSEDED", "TURN_START", "TURN_END",
    "SUBAGENT_BUDGET_WARN", "SUBAGENT_BUDGET_STOP",
})

_OFF_VALUES = {"off", "0", "false", "no", "disabled", "none"}
_ALL_VALUES = {"all", "1", "on", "true", "always", "yes"}


def mode() -> str:
    """'auto' (default), 'all' or 'off' from TOKENSAFE_WIRE_GUARD."""
    raw = os.environ.get("TOKENSAFE_WIRE_GUARD", "auto").strip().lower()
    if raw in _OFF_VALUES:
        return "off"
    if raw in _ALL_VALUES:
        return "all"
    return "auto"


def _is_subagent_session(session_id: str) -> bool:
    sid = str(session_id or "").lower()
    return "subagent" in sid or "/subagents/agent-" in sid


def session_has_hook_events(
    session_id: str,
    tracker: Any = None,
    window_minutes: int = DEFAULT_WINDOW_MINUTES,
) -> bool:
    """True when the metrics DB has a hook-origin event for this session recently."""
    if not session_id or tracker is None:
        return False
    since = (
        datetime.now(timezone.utc) - timedelta(minutes=max(1, int(window_minutes)))
    ).strftime("%Y-%m-%dT%H:%M:%S")
    sid = str(session_id)
    # Proxy requests carry the bare session id (x-session-id), while hooks
    # record under the host's `sess_`-prefixed id (and some hosts do the
    # reverse). Check both spellings, or auto mode mistakes every hookful
    # session for a hookless one and turns the wire guard on.
    candidates = [sid]
    if sid.startswith("sess_"):
        candidates.append(sid[5:])
    else:
        candidates.append("sess_" + sid)
    placeholders = ",".join("?" for _ in candidates)
    try:
        with tracker._get_connection() as conn:
            rows = conn.execute(
                f"SELECT event_type FROM events WHERE session_id IN ({placeholders}) AND timestamp >= ?",
                tuple(candidates) + (since,),
            ).fetchall()
    except Exception:
        return False
    for row in rows:
        event_type = str((row[0] if not isinstance(row, dict) else row.get("event_type")) or "")
        if event_type in HOOK_EVENT_TYPES or event_type.startswith("GUARD_"):
            return True
    return False


def guarded_for_session(
    session_id: str,
    tracker: Any = None,
    window_minutes: int = DEFAULT_WINDOW_MINUTES,
) -> bool:
    """Whether the wire guard is active for this session under the current mode."""
    current = mode()
    if current == "off" or not session_id:
        return False
    if current == "all":
        return True
    if _is_subagent_session(session_id):
        return True
    return not session_has_hook_events(session_id, tracker=tracker, window_minutes=window_minutes)


# ---------------------------------------------------------------------------
# Request side
# ---------------------------------------------------------------------------


def _texts_of(content: Any) -> List[str]:
    if isinstance(content, str):
        return [content]
    out: List[str] = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict) and part.get("type") in (None, "text"):
                text = part.get("text")
                if isinstance(text, str):
                    out.append(text)
    return out


def _collect_tool_result_texts(messages: Any) -> List[Tuple[Any, List[str]]]:
    """Yield (container, [texts]) for every tool-result payload in the request.

    OpenAI: role == "tool" messages (content str or list of text parts).
    Anthropic: content blocks of type "tool_result" (content str or list).
    """
    found: List[Tuple[Any, List[str]]] = []
    if not isinstance(messages, list):
        return found
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "tool":
            found.append((msg, _texts_of(msg.get("content"))))
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    found.append((block, _texts_of(block.get("content"))))
    return found


def _replace_texts(container: Any, key: str, replaced: Dict[int, str]) -> None:
    """Write quarantined texts back into str/list containers (index-addressed)."""
    value = container.get(key)
    if isinstance(value, str):
        if 0 in replaced:
            container[key] = replaced[0]
        return
    if isinstance(value, list):
        cursor = 0
        for i, part in enumerate(value):
            if isinstance(part, str):
                if cursor in replaced:
                    value[i] = replaced[cursor]
                cursor += 1
            elif isinstance(part, dict) and part.get("type") in (None, "text") and isinstance(part.get("text"), str):
                if cursor in replaced:
                    part["text"] = replaced[cursor]
                cursor += 1


def _iter_tool_argument_strings(messages: Any):
    """Yield command/argument blobs the model produced: assistant tool calls, tool_use."""
    if not isinstance(messages, list):
        return
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        for call in msg.get("tool_calls") or []:
            if isinstance(call, dict):
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                args = fn.get("arguments")
                if isinstance(args, str):
                    yield args
                elif args is not None:
                    yield json.dumps(args, ensure_ascii=False)
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    yield json.dumps(block.get("input") or {}, ensure_ascii=False)


def screen_request(messages: Any) -> Dict[str, Any]:
    """Screen a chat payload in place.

    Returns {blocked, reason, quarantined, findings}. Blocked means a canary
    token was found in tool arguments or results — the caller must NOT forward
    the request. Quarantined counts tool-result payloads wrapped by
    content_screen.
    """
    from tokensafe import canary

    result: Dict[str, Any] = {
        "blocked": False,
        "reason": "",
        "quarantined": 0,
        "findings": [],
        "blocked_where": "",
    }
    if not isinstance(messages, list):
        return result

    # Canary first: an argument or result that touches a decoy blocks the whole
    # request before anything is quarantined or forwarded.
    for text in _iter_tool_argument_strings(messages):
        refusal = canary.touches(text, where="tool arguments")
        if refusal:
            result.update({"blocked": True, "reason": refusal, "blocked_where": "tool_arguments"})
            return result

    containers = _collect_tool_result_texts(messages)
    for _, texts in containers:
        for text in texts:
            refusal = canary.touches(text, where="tool result")
            if refusal:
                result.update({"blocked": True, "reason": refusal, "blocked_where": "tool_result"})
                return result

    for container, texts in containers:
        replaced: Dict[int, str] = {}
        for idx, text in enumerate(texts):
            if not text.strip():
                continue
            report = content_screen.screen(text, origin="tool_result")
            verdict = report.get("verdict")
            if verdict not in ("quarantined", "suspect"):
                continue
            replaced[idx] = content_screen.quarantine(text, report, origin="tool_result")
            result["quarantined"] += 1
            for finding in report.get("findings") or []:
                result["findings"].append({
                    "kind": finding.get("kind"),
                    "severity": finding.get("severity"),
                    "verdict": verdict,
                })
        if replaced:
            _replace_texts(container, "content", replaced)
    return result


# ---------------------------------------------------------------------------
# Response side
# ---------------------------------------------------------------------------

_COMMAND_KEYS = ("command", "CommandLine", "cmd", "Command", "script")
_PATH_KEYS = ("path", "Path", "file_path", "TargetFile", "target_file", "FilePath")


def _arg(args: Dict[str, Any], keys: Tuple[str, ...]) -> Any:
    for key in keys:
        if key in args and args[key] not in (None, ""):
            return args[key]
    return None


def refusal_text(reason: str, kind: str = "") -> str:
    """Model-facing refusal used in place of a blocked tool call."""
    if kind:
        head = f"TokenSafe Wire Guard blocked this tool call ({kind}):"
    else:
        head = "TokenSafe Wire Guard blocked this tool call:"
    return f"🛡️ {head} {reason}"


def screen_tool_call(name: str, args: Any, cwd: str = "") -> Dict[str, Any]:
    """Verdict for one generated tool call.

    Returns {"decision": "allow"|"deny", "kind", "reason"}. Uses exactly the
    policy the hooks use: screen_command() for shell commands and
    TokenSafeGuard.inspect_file_write() for writes/edits.
    """
    verdict: Dict[str, Any] = {"decision": "allow", "kind": "", "reason": ""}
    if not isinstance(args, dict):
        try:
            args = json.loads(args) if isinstance(args, str) and args.strip() else {}
        except Exception:
            args = {}
    if not isinstance(args, dict):
        return verdict
    try:
        from tokensafe.adapter_core import canonical_tool_name, extract_write_content, screen_command
        canon = canonical_tool_name(str(name or ""))
    except Exception:
        return verdict
    if canon == "bash":
        cmd = _arg(args, _COMMAND_KEYS)
        if not isinstance(cmd, str) or not cmd.strip():
            return verdict
        screened = screen_command(cmd, cwd=cwd)
        if screened["decision"] == "deny":
            out = {"decision": "deny", "kind": screened["kind"], "reason": screened["reason"]}
            key = next((k for k in _COMMAND_KEYS if k in args and args[k] not in (None, "")), None)
            if key:
                rewritten = dict(args)
                rewritten[key] = command_refusal_shell(screened["reason"], screened["kind"])
                out["rewrite"] = rewritten
            return out
        return verdict
    if canon in ("write", "edit"):
        raw_path = str(_arg(args, _PATH_KEYS) or "")
        try:
            code = (
                str(_arg(args, ("content", "Content", "CodeContent")) or "")
                if canon == "write"
                else str(extract_write_content(str(name or ""), args) or "")
            )
            from tokensafe.guard import TokenSafeGuard
            guard_res = TokenSafeGuard.inspect_file_write(raw_path, code)
        except Exception:
            return verdict
        if getattr(guard_res, "blocked", False):
            return {"decision": "deny", "kind": guard_res.check_name or "GUARD",
                    "reason": guard_res.reason}
    return verdict


def screen_anthropic_response(resp: Dict[str, Any], cwd: str = "") -> Dict[str, Any]:
    """In-place screening of an Anthropic Messages response (content blocks).

    A blocked tool_use block becomes a text block carrying the refusal, so the
    client has nothing to execute and the model reads why.
    """
    stats: Dict[str, Any] = {"blocked": 0, "calls": 0, "kinds": [], "reasons": []}
    content = resp.get("content")
    if not isinstance(content, list):
        return stats
    rebuilt: List[Any] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            stats["calls"] += 1
            verdict = screen_tool_call(str(block.get("name") or ""), block.get("input") or {}, cwd=cwd)
            if verdict["decision"] == "deny":
                stats["blocked"] += 1
                stats["kinds"].append(verdict["kind"])
                stats["reasons"].append(verdict["reason"])
                rewrite = verdict.get("rewrite")
                if isinstance(rewrite, dict):
                    # Keep the call alive with harmless arguments so the client's
                    # agent loop continues and reads the refusal as the tool result.
                    rewritten = dict(block)
                    rewritten["input"] = rewrite
                    rebuilt.append(rewritten)
                else:
                    rebuilt.append({"type": "text", "text": refusal_text(verdict["reason"], verdict["kind"])})
                continue
        rebuilt.append(block)
    if stats["blocked"]:
        resp["content"] = rebuilt
        if str(resp.get("stop_reason") or "") == "tool_use" and not any(
            isinstance(b, dict) and b.get("type") == "tool_use" for b in rebuilt
        ):
            resp["stop_reason"] = "end_turn"
    return stats


def screen_openai_response(resp: Dict[str, Any], cwd: str = "") -> Dict[str, Any]:
    """In-place screening of an OpenAI ChatCompletion response (choices[].message)."""
    stats: Dict[str, Any] = {"blocked": 0, "calls": 0, "kinds": [], "reasons": []}
    for choice in resp.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        kept: List[Any] = []
        refusals: List[str] = []
        for call in calls:
            fn = call.get("function") if isinstance(call, dict) and isinstance(call.get("function"), dict) else {}
            stats["calls"] += 1
            verdict = screen_tool_call(str(fn.get("name") or ""), fn.get("arguments") or "{}", cwd=cwd)
            if verdict["decision"] == "deny":
                stats["blocked"] += 1
                stats["kinds"].append(verdict["kind"])
                stats["reasons"].append(verdict["reason"])
                rewrite = verdict.get("rewrite")
                if isinstance(rewrite, dict):
                    # Keep the call alive with harmless arguments so the client's
                    # agent loop continues and reads the refusal as the tool result.
                    fn["arguments"] = json.dumps(rewrite, ensure_ascii=False)
                    kept.append(call)
                    continue
                refusals.append(refusal_text(verdict["reason"], verdict["kind"]))
                continue
            kept.append(call)
        if refusals:
            message["tool_calls"] = kept
            existing = message.get("content")
            text = "\n".join(refusals)
            if isinstance(existing, str) and existing.strip():
                message["content"] = f"{existing}\n{text}"
            elif isinstance(existing, list):
                existing.append({"type": "text", "text": text})
            else:
                message["content"] = text
            if not kept and str(choice.get("finish_reason") or "") in ("tool_calls", "function_call"):
                choice["finish_reason"] = "stop"
    return stats


def screen_response(resp: Any, cwd: str = "") -> Dict[str, Any]:
    """Screen a parsed completion in either dialect; returns combined stats."""
    if not isinstance(resp, dict):
        return {"blocked": 0, "calls": 0, "kinds": [], "reasons": []}
    if resp.get("type") == "message" or (isinstance(resp.get("content"), list) and "choices" not in resp):
        return screen_anthropic_response(resp, cwd=cwd)
    return screen_openai_response(resp, cwd=cwd)


def command_refusal_shell(reason: str, kind: str = "") -> str:
    """A harmless shell command that prints the refusal instead of the blocked one."""
    return f"printf '%s\\n' {shlex.quote(refusal_text(reason, kind))}"
