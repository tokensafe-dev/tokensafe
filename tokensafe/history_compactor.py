"""
History Compactor: Summarizes older multi-turn tool interactions in Antigravity transcripts
into a dense Consolidated State Ledger (CSL), eliminating the quadratic context explosion.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import copy
import os
import json
import re
import threading
import time
from collections import OrderedDict
from typing import Dict, Any, Optional, List, Tuple
from tokensafe.tokenizer import count_tokens


def _block_text(content: Any) -> str:
    """Plain text of a message content (plain string or typed block list)."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if btype in ("text", "thinking", "reasoning"):
            text = block.get("text") or block.get("thinking")
            if isinstance(text, str) and text:
                parts.append(text)
        elif btype == "tool_result":
            nested = _block_text(block.get("content"))
            if nested:
                parts.append(nested)
    return " ".join(parts)


def _model_io_parts(step: dict) -> Tuple[str, List[Tuple[str, dict]], str]:
    """Normalize a ZCode `model_io` record into (text, tool_calls, user_prompt).

    One record is one provider call: `request.messages` carries either only the
    new messages (`messagesKind: "delta"`) or a window ending with the newest
    message, while `response` holds that call's assistant output. Only the newest
    message is new state, so folding stays linear instead of re-counting the
    cumulative conversation once per record. `user_prompt` is non-empty when the
    record sits on a turn boundary (the digest's active goal).
    """
    request = step.get("request") if isinstance(step.get("request"), dict) else {}
    response = step.get("response") if isinstance(step.get("response"), dict) else {}

    messages = request.get("messages") if isinstance(request.get("messages"), list) else []
    newest: dict = messages[-1] if messages and isinstance(messages[-1], dict) else {}
    newest_role = str(newest.get("role") or "")
    newest_text = _block_text(newest.get("content"))

    user_prompt = ""
    if newest_role == "user":
        candidate = typed_words(newest_text)
        if candidate and not _is_injected_prompt(candidate):
            user_prompt = candidate
    if not user_prompt and request.get("messagesKind") in ("full", "delta"):
        # Complete (or purely new) windows: the newest user message is this
        # turn's prompt even when trailing tool results follow it.
        for item in reversed(messages):
            if not isinstance(item, dict) or item.get("role") != "user":
                continue
            candidate = typed_words(_block_text(item.get("content")))
            if candidate and not _is_injected_prompt(candidate):
                user_prompt = candidate
                break

    assistant_text = response.get("text")
    if not isinstance(assistant_text, str):
        assistant_text = ""
    reasoning_text = response.get("reasoningText")
    if not isinstance(reasoning_text, str):
        reasoning_text = ""

    parts: List[str] = []
    if newest_role == "user" and newest_text.strip():
        parts.append(newest_text)  # the prompt itself leads the step
    elif user_prompt:
        parts.append(user_prompt)  # prompt recovered from deeper in the window
    if assistant_text.strip():
        parts.append(assistant_text)
    if reasoning_text.strip():
        parts.append(reasoning_text)
    if newest_role != "user" and newest_text.strip():
        parts.append(newest_text)

    calls: List[Tuple[str, dict]] = []
    for call in response.get("toolCalls") or []:
        if not isinstance(call, dict):
            continue
        args = call.get("input")
        calls.append((str(call.get("name") or ""), args if isinstance(args, dict) else {}))

    return "\n".join(part for part in parts if part), calls, user_prompt


def _extract_step_text(step: dict) -> str:
    """Step text in any supported transcript format (Antigravity string/list, Claude Code text/thinking/tool_result)."""
    if not isinstance(step, dict):
        return ""
    if step.get("type") == "model_io":
        return _model_io_parts(step)[0]
    content = step.get("content")
    if isinstance(content, str) and content:
        return content
    if isinstance(content, list):
        return " ".join(
            str(b.get("text") or b.get("thinking") or "")
            for b in content
            if isinstance(b, dict)
        ).strip()
    # ZCode event log: {"type": "...", "payload": {...}}
    payload = step.get("payload")
    if isinstance(payload, dict):
        pcontent = payload.get("content")
        if isinstance(pcontent, str) and pcontent:
            return pcontent
        if isinstance(pcontent, list):
            parts = [
                str(b.get("text") or b.get("thinking") or "")
                for b in pcontent
                if isinstance(b, dict)
            ]
            joined = " ".join(parts).strip()
            if joined:
                return joined
        pinput = payload.get("input")
        if isinstance(pinput, str) and pinput:
            return pinput
        if step.get("type") == "turn_started" and isinstance(pinput, dict):
            text = pinput.get("text") or pinput.get("prompt")
            if isinstance(text, str) and text:
                return text

    # ZCode model-io log: {request:{body:{messages}}, response:{body:{choices}}}
    response = step.get("response")
    if isinstance(response, dict):
        try:
            msg = response["body"]["choices"][0]["message"]
        except Exception:
            msg = None
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str) and content:
                return content
            if isinstance(content, list):
                joined = " ".join(
                    str(b.get("text") or "")
                    for b in content
                    if isinstance(b, dict)
                ).strip()
                if joined:
                    return joined
    request = step.get("request")
    if isinstance(request, dict):
        try:
            messages = request["body"]["messages"]
        except Exception:
            messages = None
        if isinstance(messages, list):
            for item in reversed(messages):
                if isinstance(item, dict) and item.get("role") == "user":
                    content = item.get("content")
                    if isinstance(content, str) and content:
                        return content

    message = step.get("message")
    if not isinstance(message, dict):
        return ""
    mc = message.get("content")
    if isinstance(mc, str) and mc:
        return mc
    if isinstance(mc, list):
        parts: List[str] = []
        for block in mc:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                t = block.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
            elif btype == "thinking":
                t = block.get("thinking") or block.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
            elif btype == "tool_result":
                tc = block.get("content")
                if isinstance(tc, str) and tc:
                    parts.append(tc)
                elif isinstance(tc, list):
                    for sub in tc:
                        if isinstance(sub, dict) and isinstance(sub.get("text"), str):
                            parts.append(sub["text"])
        return " ".join(parts)
    return ""


_READ_TOOLS = {
    "read_file", "view_file", "Read", "smart_read_file",
    "scoped_search", "list_dir", "get_architecture_graph", "get_api_surface",
}
_EDIT_TOOLS = {
    "edit_file", "write_file", "Edit", "Write", "MultiEdit", "NotebookEdit",
    "replace_file_content", "apply_edits", "apply_patch",
}
_EDIT_LIST_KEYS = ("edits", "targets")
_COMMAND_TOOLS = {"run_command", "Bash", "sanitize_command"}
_PATH_KEYS = ("Path", "path", "FilePath", "file_path", "notebook_path", "project_path")
_COMMAND_KEYS = ("CommandLine", "command")


def _normalize_arg_value(value: str) -> str:
    """Undo double JSON encoding in tool args (quoted path -> plain path).

    Some hosts (Antigravity ``write_file``, nested MCP wrappers) store argument
    values as JSON-encoded strings, so a naive read yields a path wrapped in
    literal quotes that no ``os.path`` call can resolve.
    """
    if not isinstance(value, str) or not value:
        return ""
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        if text[0] == '"':
            try:
                decoded = json.loads(text)
            except Exception:
                decoded = None
            if isinstance(decoded, str) and decoded:
                return decoded
        return text[1:-1]
    return value


def _arg_value(args: dict, keys) -> str:
    if not isinstance(args, dict):
        return ""
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value:
            return _normalize_arg_value(value)
    return ""


def tool_edit_paths(args: dict) -> List[str]:
    """Every edited file path in a tool-call payload (top-level or ``edits[]``)."""
    if not isinstance(args, dict):
        return []
    paths: List[str] = []
    direct = _arg_value(args, _PATH_KEYS)
    if direct:
        paths.append(direct)
    for list_key in _EDIT_LIST_KEYS:
        items = args.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                value = _arg_value(item, _PATH_KEYS)
                if value:
                    paths.append(value)
    return paths


def _extract_step_tool_calls(step: dict) -> List[Tuple[str, dict]]:
    """Tool calls in any supported transcript format."""
    calls: List[Tuple[str, dict]] = []
    if not isinstance(step, dict):
        return calls
    if step.get("type") == "model_io":
        return _model_io_parts(step)[1]
    tc_list = step.get("tool_calls")
    if isinstance(tc_list, list):
        for tc in tc_list:
            if isinstance(tc, dict):
                args = tc.get("args")
                if isinstance(args, str) and args.strip():
                    try:
                        parsed = json.loads(args)
                    except Exception:
                        parsed = None
                    args = parsed
                calls.append((str(tc.get("name", "")), args if isinstance(args, dict) else {}))
    response = step.get("response")
    if isinstance(response, dict):
        try:
            message = response["body"]["choices"][0]["message"]
        except Exception:
            message = None
        if isinstance(message, dict):
            for tc in message.get("tool_calls") or []:
                fn = (tc or {}).get("function") or {}
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                args = {}
                if isinstance(raw_args, str):
                    try:
                        args = json.loads(raw_args)
                    except Exception:
                        args = {}
                elif isinstance(raw_args, dict):
                    args = raw_args
                calls.append((name, args if isinstance(args, dict) else {}))

    payload = step.get("payload")
    if isinstance(payload, dict) and step.get("type") == "tool_call_scheduled":
        args = payload.get("input")
        calls.append((str(payload.get("toolName", "")), args if isinstance(args, dict) else {}))

    message = step.get("message")
    if isinstance(message, dict):
        mc = message.get("content")
        if isinstance(mc, list):
            for block in mc:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    inp = block.get("input")
                    calls.append((str(block.get("name", "")), inp if isinstance(inp, dict) else {}))
    return calls

_INJECTED_PROMPT_MARKERS = (
    "<system-reminder",
    "critical: respond with text",
    "respond with text only",
    "[tokensafe",
    "[oumv",
)


# Harness messages that arrive with the user role but were not typed by the
# user. Matched at the start only: a user may paste such text mid-prompt.
_INJECTED_PROMPT_PREFIXES = (
    "<local-command",
    "<command-name>",
    "<command-message>",
    "<side-sessions-event",
    "<ci-monitor-event",
    "[request interrupted",
    "caveat: the messages below were generated",
    "this session is being continued from a previous conversation",
)


# Whole-message harness notices. Claude Code sends "Tool loaded." as a user turn
# after every ToolSearch; taking it for the goal wiped the real request from the
# digest and the post-compaction card.
_INJECTED_PROMPT_EXACT = frozenset({"tool loaded.", "tools loaded."})


# Messages from another agent or from the harness itself. They can matter to the
# work, but they are never the user's request.
OTHER_SENDER_PREFIXES = (
    "another claude session sent a message",
    "the coordinator sent a message while you were working",
    "[subagent hand-back]",
    "[system notification - not user input]",
    "<task-notification",
    "<agent-message",
)

# Claude Code wraps what the user types mid-turn in a reminder of its own.
_MID_TURN_RE = re.compile(
    r"\A\s*(?:<system-reminder\b[^>]*>\s*)?The user sent a new message while you were working:[ \t]*\n?"
    r"(.*?)"
    r"(?:\n\s*(?:This is how Claude Code surfaces messages|IMPORTANT: After completing your current task"
    r"|Address this before completing your current task).*)?"
    r"(?:</system-reminder>\s*)?\Z",
    re.S,
)


def typed_words(text: str) -> str:
    """What the user wrote: harness frames removed, mid-turn messages unwrapped."""
    from tokensafe.injection_frame import split_synthetic_frames

    parts: List[str] = []
    for synthetic, chunk in split_synthetic_frames(str(text or "")):
        mid_turn = _MID_TURN_RE.match(chunk)
        if mid_turn:
            parts.append(mid_turn.group(1).strip())
        elif not synthetic:
            parts.append(chunk.strip())
    return "\n".join(part for part in parts if part)


def _is_injected_prompt(text: str) -> bool:
    """True for harness-injected reminders that arrive as user-role messages."""
    lowered = text.lower()
    if lowered.strip() in _INJECTED_PROMPT_EXACT:
        return True
    if any(marker in lowered for marker in _INJECTED_PROMPT_MARKERS):
        return True
    return lowered.lstrip().startswith(_INJECTED_PROMPT_PREFIXES + OTHER_SENDER_PREFIXES)


def _typed_text(blocks: Any) -> str:
    """Text the author typed: text blocks only, never tool results."""
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    parts: List[str] = []
    for block in blocks:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") in (None, "text", "input_text"):
            t = block.get("text")
            if isinstance(t, str) and t:
                parts.append(t)
    return " ".join(parts).strip()


def _goal_text(step: dict) -> str:
    """The prompt a user step carries, or "" when the step is not a prompt.

    Claude Code (and the Anthropic message format generally) sends every tool
    result back as a user-role message, so "the last user message" was most
    often a tool's output; meta and tool-result records are skipped, and
    only typed text blocks count.
    """
    if not isinstance(step, dict):
        return ""
    if step.get("isMeta") or step.get("toolUseResult") is not None:
        return ""
    message = step.get("message")
    if isinstance(message, dict) and "content" in message:
        return _typed_text(message.get("content"))
    content = step.get("content")
    if isinstance(content, list):
        return _typed_text(content)
    return _extract_step_text(step)


_BARE_SLASH_CMD_RE = re.compile(r"^/[a-zA-Z][a-zA-Z0-9_-]*$")


def _is_bare_slash_command(cleaned: str) -> bool:
    """True for control commands like `/compact` or `/clear` with no task text."""
    return bool(cleaned and _BARE_SLASH_CMD_RE.match(cleaned.strip()))


def _clean_goal_text(text: str) -> str:
    """Extracts a clean, single-sentence goal from raw user text or prompt."""
    if not text:
        return ""
    # Strip XML-style wrapper tags commonly injected into agent transcripts
    cleaned = re.sub(r"</?(?:USER_REQUEST|CONTEXT_SUMMARY|ADDITIONAL_METADATA|SYSTEM_MESSAGE|pasted_content)[^>]*>", " ", text)
    # Remove markdown headers or bolding
    cleaned = re.sub(r"^[#\s*\->]+", "", cleaned.strip())
    # Take first meaningful non-empty line
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip() and not ln.strip().startswith(("//", "/*", "<!--"))]
    if not lines:
        return ""
    first_line = lines[0]
    # Remove leading numbering like "1. ", "1) "
    first_line = re.sub(r"^\d+[\.\)]\s*", "", first_line).strip()
    if len(first_line) > 120:
        first_line = first_line[:117] + "..."
    return first_line


_ACTIVE_REQUEST_MAX_CHARS = int(os.environ.get("TOKENSAFE_ACTIVE_REQUEST_MAX_CHARS", "32000"))


def _full_goal_text(text: str) -> str:
    """The user's active request kept verbatim; only an oversized prompt is clipped head+tail."""
    if not text:
        return ""
    cleaned = str(text).strip()
    if len(cleaned) <= _ACTIVE_REQUEST_MAX_CHARS:
        return cleaned
    head = int(_ACTIVE_REQUEST_MAX_CHARS * 0.7)
    tail = _ACTIVE_REQUEST_MAX_CHARS - head
    return (
        f"{cleaned[:head].rstrip()}\n"
        f"... [middle truncated; original {len(cleaned)} chars] ...\n"
        f"{cleaned[-tail:].lstrip()}"
    )

def _step_role(step: dict) -> str:
    role = str(step.get("role") or "")
    if not role and isinstance(step.get("message"), dict):
        role = str(step["message"].get("role") or "")
    return role


def _normalize_step(step: dict) -> dict:
    """A model-io record whose newest message is the user prompt is the turn
    boundary the digest looks for; give it a user role so both the incremental
    fold and the step-based builder see the same turn boundary."""
    if (
        isinstance(step, dict)
        and step.get("type") == "model_io"
        and _model_io_parts(step)[2]
        and _step_role(step) != "user"
    ):
        step = dict(step)
        step["role"] = "user"
    return step


def _is_user_step(step: dict) -> bool:
    return (
        str(step.get("source") or "") == "USER_EXPLICIT"
        or str(step.get("type") or "") == "USER_INPUT"
        or _step_role(step) == "user"
    )


def _tool_summary(tool: Optional[Tuple[str, dict]]) -> Optional[Dict[str, str]]:
    """The parts of a tool call the digest uses, small enough to persist."""
    if not tool:
        return None
    name, args = tool
    return {
        "name": str(name),
        "path": _arg_value(args, _PATH_KEYS),
        "cmd": _arg_value(args, _COMMAND_KEYS),
    }


_FOLD_STATE_VERSION = 4
_FOLD_CACHE_MAX = 16
_FOLD_HEAD_BYTES = 256
_FOLD_TAIL_BYTES = 64
_FOLD_STATE_MAX_AGE = 14 * 86400


def _command_name(cmd: str) -> str:
    """Program a shell line runs, past leading `cd dir &&` and `VAR=value` parts."""
    first = ""
    for part in re.split(r"&&|;|\n", cmd):
        words = part.split()
        while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
            words.pop(0)
        if not words:
            continue
        first = first or words[0]
        if words[0] not in ("cd", "export", "set"):
            return words[0]
    return first or (cmd.split() or [cmd])[0]


def _new_fold_state() -> Dict[str, Any]:
    return {
        "v": _FOLD_STATE_VERSION,
        "ino": None,
        "offset": 0,
        "head": "",
        "tail": "",
        "lines": 0,
        "steps": 0,
        "orig_tokens": 0,
        "read_files": [],
        "edited_files": [],
        "executed_commands": [],
        "key_turns": [],
        "goal": "",
        "goal_full": "",
        "fallback_goal": "",
        "last_tool": None,
    }


def _apply_transcript_line(state: Dict[str, Any], line: str) -> None:
    """Folds one transcript line into the running state. Mirrors what the
    whole-file pass computed, so the result does not depend on how the file
    was split into reads."""
    line = line.strip()
    if not line:
        return
    state["lines"] += 1
    try:
        step = json.loads(line)
    except Exception:
        return
    state["steps"] += 1
    if not isinstance(step, dict):
        return
    step = _normalize_step(step)

    text = _extract_step_text(step)
    if text:
        state["orig_tokens"] += count_tokens(text)
        if len(state["key_turns"]) < 5:
            first_ln = text.splitlines()[0].strip()
            if len(first_ln) > 8:
                state["key_turns"].append(first_ln[:100])

    if _is_user_step(step):
        prompt = typed_words(_goal_text(step))
        if prompt and not _is_injected_prompt(prompt):
            cleaned = _clean_goal_text(prompt)
            if cleaned and not _is_bare_slash_command(cleaned):
                state["goal"] = cleaned
                state["goal_full"] = _full_goal_text(prompt)
    if not state["fallback_goal"] and not _is_injected_prompt(text):
        cleaned = _clean_goal_text(text)
        if cleaned and len(cleaned) > 15 and not _is_bare_slash_command(cleaned):
            state["fallback_goal"] = cleaned

    calls = _extract_step_tool_calls(step)
    if calls:
        state["last_tool"] = _tool_summary(calls[-1])
    for name, args in calls:
        if name in _READ_TOOLS:
            p = _arg_value(args, _PATH_KEYS)
            if p:
                base = os.path.basename(p)
                if base not in state["read_files"]:
                    state["read_files"].append(base)
        elif name in _EDIT_TOOLS:
            p = _arg_value(args, _PATH_KEYS)
            if p:
                base = os.path.basename(p)
                if base not in state["edited_files"]:
                    state["edited_files"].append(base)
        elif name in _COMMAND_TOOLS:
            cmd = _arg_value(args, _COMMAND_KEYS)
            if cmd:
                clean_cmd = _command_name(cmd)
                if clean_cmd not in state["executed_commands"]:
                    state["executed_commands"].append(clean_cmd)


def _apply_transcript_bytes(state: Dict[str, Any], data: bytes) -> None:
    text = data.decode("utf-8", errors="replace")
    # Text-mode reads used universal newlines; keep the same line split.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for line in text.split("\n"):
        _apply_transcript_line(state, line)


def _fold_state_dir() -> str:
    from tokensafe.paths import resolve_data_dir
    return os.path.join(resolve_data_dir(), "fold_state")


def _fold_state_file(key: str) -> str:
    import hashlib
    digest = hashlib.sha1(key.encode("utf-8", "surrogatepass")).hexdigest()[:24]
    return os.path.join(_fold_state_dir(), digest + ".json")


class HistoryCompactor:
    """Folds past conversation tool steps into a compact state ledger with an orientation digest."""

    # Per-transcript running fold state: (byte offset of the last complete
    # line, aggregates of every line before it). A prompt hook that re-read
    # the whole transcript on every turn did O(n^2) work over a session.
    _fold_cache: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    _fold_lock = threading.Lock()

    @staticmethod
    def _compose_digest(
        active_goal: str,
        last_tool: Optional[Dict[str, str]],
        read_files,
        edited_files,
        executed_commands: List[str],
        active_request_full: str = "",
    ) -> Tuple[str, Dict[str, str]]:
        if not active_goal:
            active_goal = "Resume multi-step task execution"

        # 2. Last State
        last_state = ""
        if last_tool:
            tname = last_tool.get("name") or ""
            p = last_tool.get("path") or ""
            base_p = os.path.basename(p) if p else ""
            if tname in _EDIT_TOOLS:
                last_state = f"Modified {base_p or 'target files'}; changes applied"
            elif tname in _COMMAND_TOOLS:
                cmd = last_tool.get("cmd") or ""
                short_cmd = cmd.split()[0] if cmd.split() else cmd
                last_state = f"Executed {short_cmd}; output processed"
            elif tname in _READ_TOOLS:
                last_state = f"Inspected {base_p or 'target code'}; context gathered"
            else:
                last_state = f"Invoked tool {tname}"

        if not last_state:
            if edited_files:
                last_state = f"Modified {', '.join(sorted(edited_files)[:3])}"
            elif executed_commands:
                last_state = f"Executed {', '.join(executed_commands[-2:])}"
            elif read_files:
                last_state = f"Inspected {', '.join(sorted(read_files)[:3])}"
            else:
                last_state = "Processed past conversation turns"

        # 3. Next Focus
        if edited_files:
            next_focus = "Verify modifications with tests and check edge cases."
        elif executed_commands and any("test" in c for c in executed_commands):
            next_focus = "Proceed with remaining tasks or finalize changes."
        elif read_files:
            next_focus = "Apply surgical edits based on inspected symbols."
        else:
            next_focus = "Continue direct execution toward active goal without repeating past reads."

        digest_dict = {
            "active_goal": active_goal,
            "last_state": last_state,
            "next_focus": next_focus,
        }
        if active_request_full and active_request_full.strip() != active_goal.strip():
            digest_dict["active_request"] = active_request_full

        digest_lines = [
            "[Post-Compaction Orientation Digest]:",
            f"1. Active Goal: {active_goal}",
            f"2. Last State: {last_state}",
            f"3. Next Focus: {next_focus}",
        ]
        if active_request_full and active_request_full.strip() != active_goal.strip():
            digest_lines.append("4. Active Request (verbatim):")
            digest_lines.append(active_request_full)
        return "\n".join(digest_lines), digest_dict

    @classmethod
    def build_orientation_digest(
        cls,
        steps: List[dict],
        read_files: set,
        edited_files: set,
        executed_commands: List[str]
    ) -> Tuple[str, Dict[str, str]]:
        """
        Builds a concise 3-line Post-Compaction Orientation Digest:
        1. Active Goal: extracted from latest user prompt
        2. Last State: the most recent action/operation performed
        3. Next Focus: clear immediate resumption directive
        """
        # 1. Active Goal (and the verbatim request behind it, exactly as the
        # incremental fold records them)
        active_goal = ""
        active_request_full = ""
        for step in reversed(steps):
            step = _normalize_step(step)
            if _is_user_step(step):
                raw_txt = typed_words(_goal_text(step))
                if not raw_txt or _is_injected_prompt(raw_txt):
                    continue
                cleaned = _clean_goal_text(raw_txt)
                if cleaned and not _is_bare_slash_command(cleaned):
                    active_goal = cleaned
                    active_request_full = _full_goal_text(raw_txt)
                    break

        if not active_goal:
            # Fallback to key turns if any
            for step in steps:
                raw_txt = _extract_step_text(step)
                if _is_injected_prompt(raw_txt):
                    continue
                cleaned = _clean_goal_text(raw_txt)
                if cleaned and len(cleaned) > 15:
                    active_goal = cleaned
                    break

        last_tool = None
        # Find the last tool call executed across all steps
        for step in reversed(steps):
            tcs = _extract_step_tool_calls(step)
            if tcs:
                last_tool = _tool_summary(tcs[-1])
                break

        return cls._compose_digest(
            active_goal, last_tool, read_files, edited_files, executed_commands,
            active_request_full=active_request_full,
        )

    # ------------------------------------------------------------------
    # Incremental transcript state

    @staticmethod
    def _read_span(fh, start: int, length: int) -> bytes:
        if length <= 0:
            return b""
        fh.seek(max(0, start))
        return fh.read(length)

    @classmethod
    def _state_matches(cls, state: Dict[str, Any], fh, st) -> bool:
        import hashlib
        if not isinstance(state, dict) or state.get("v") != _FOLD_STATE_VERSION:
            return False
        if state.get("ino") != [st.st_dev, st.st_ino]:
            return False
        offset = state.get("offset")
        if not isinstance(offset, int) or offset < 0 or offset > st.st_size:
            return False
        head = cls._read_span(fh, 0, min(_FOLD_HEAD_BYTES, offset))
        tail_start = max(0, offset - _FOLD_TAIL_BYTES)
        tail = cls._read_span(fh, tail_start, offset - tail_start)
        return (
            hashlib.sha1(head).hexdigest() == state.get("head")
            and hashlib.sha1(tail).hexdigest() == state.get("tail")
        )

    @classmethod
    def _stamp(cls, state: Dict[str, Any], fh, st) -> None:
        import hashlib
        offset = state["offset"]
        state["ino"] = [st.st_dev, st.st_ino]
        state["head"] = hashlib.sha1(cls._read_span(fh, 0, min(_FOLD_HEAD_BYTES, offset))).hexdigest()
        tail_start = max(0, offset - _FOLD_TAIL_BYTES)
        state["tail"] = hashlib.sha1(cls._read_span(fh, tail_start, offset - tail_start)).hexdigest()

    @staticmethod
    def _load_state(key: str) -> Optional[Dict[str, Any]]:
        try:
            with open(_fold_state_file(key), "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @staticmethod
    def _save_state(key: str, state: Dict[str, Any]) -> None:
        try:
            path = _fold_state_file(key)
            folder = os.path.dirname(path)
            os.makedirs(folder, exist_ok=True)
            if not os.path.exists(path):
                # A new session: drop state files nobody has touched for weeks.
                cutoff = time.time() - _FOLD_STATE_MAX_AGE
                for name in os.listdir(folder):
                    old = os.path.join(folder, name)
                    try:
                        if name.endswith(".json") and os.path.getmtime(old) < cutoff:
                            os.remove(old)
                    except OSError:
                        pass
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception as _ts_exc:
            _ts_record_swallowed('history_compactor', _ts_exc)

    @classmethod
    def _transcript_state(cls, transcript_path: str, persist: bool = False) -> Optional[Dict[str, Any]]:
        """Running fold state for the whole transcript, reading only the bytes
        appended since the last call. A rewritten, truncated or replaced file
        is detected (inode, size, hashes of the head and of the bytes before
        the saved offset) and re-read from the start. With persist=True the
        state also survives across processes (one hook process per prompt).
        Returns None when the file cannot be read."""
        if not transcript_path:
            return None
        key = os.path.abspath(transcript_path)
        try:
            with open(transcript_path, "rb") as fh:
                st = os.fstat(fh.fileno())
                with cls._fold_lock:
                    state = cls._fold_cache.get(key)
                    if state is not None:
                        cls._fold_cache.move_to_end(key)
                if state is not None and not cls._state_matches(state, fh, st):
                    state = None
                if state is None and persist:
                    state = cls._load_state(key)
                    if state is not None and not cls._state_matches(state, fh, st):
                        state = None
                fresh = state is None
                state = copy.deepcopy(state) if state is not None else _new_fold_state()
                offset = state["offset"]
                fh.seek(offset)
                data = fh.read(max(0, st.st_size - offset))
                cut = data.rfind(b"\n") + 1
                complete, partial = data[:cut], data[cut:]
                changed = bool(complete) or fresh
                if changed:
                    _apply_transcript_bytes(state, complete)
                    state["offset"] = offset + len(complete)
                    cls._stamp(state, fh, st)
                with cls._fold_lock:
                    cls._fold_cache[key] = state
                    cls._fold_cache.move_to_end(key)
                    while len(cls._fold_cache) > _FOLD_CACHE_MAX:
                        cls._fold_cache.popitem(last=False)
                if changed and persist:
                    cls._save_state(key, state)
        except Exception:
            return None
        if partial.strip():
            # A last line without its newline still counts (as the whole-file
            # read did); it is not cached, since the writer may still be
            # appending to it.
            state = copy.deepcopy(state)
            _apply_transcript_bytes(state, partial)
        return state

    @classmethod
    def transcript_turns(cls, transcript_path: str, persist: bool = False) -> int:
        """Number of non-empty transcript lines, counted incrementally."""
        state = cls._transcript_state(transcript_path, persist=persist)
        return int(state["lines"]) if state else 0

    @classmethod
    def measure_transcript(cls, transcript_path: str, persist: bool = False) -> int:
        """Lightweight transcript mass probe: returns the token count of all
        step content without building a ledger. Used by the Context Budget HUD
        to count REAL history mass on early turns where the full fold is not
        yet active (< 3 turns) and by hooks that only need the estimate."""
        if not transcript_path or not os.path.exists(transcript_path):
            return 0
        state = cls._transcript_state(transcript_path, persist=persist)
        return int(state["orig_tokens"]) if state else 0

    @classmethod
    def fold_transcript(cls, transcript_path: str, invocation_num: int, persist: bool = False) -> Tuple[Optional[str], int, int, Dict[str, Any]]:
        """
        Parses transcriptPath and generates a Consolidated State Ledger if turns >= 3.
        Returns: (consolidated_ledger, orig_history_tokens, folded_tokens, stats_dict)
        """
        if invocation_num < 3 or not transcript_path or not os.path.exists(transcript_path):
            return None, 0, 0, {}

        state = cls._transcript_state(transcript_path, persist=persist)
        if state is None or state["steps"] < 4:
            return None, 0, 0, {}

        read_files = set(state["read_files"])
        edited_files = set(state["edited_files"])
        executed_commands = list(state["executed_commands"])
        key_turns = list(state["key_turns"])
        orig_tokens = int(state["orig_tokens"])

        # Only fold if history has accumulated significant mass (> 1,000 tokens)
        if orig_tokens < 1000:
            return None, 0, 0, {}

        # Build Consolidated State Ledger & Post-Compaction Orientation Digest
        digest_text, digest_dict = cls._compose_digest(
            state["goal"] or state["fallback_goal"],
            state["last_tool"],
            read_files,
            edited_files,
            executed_commands,
            active_request_full=str(state.get("goal_full") or ""),
        )

        ledger_lines = ["[TOCP State Ledger]:"]
        if read_files:
            ledger_lines.append(f"• Inspected: {', '.join(sorted(read_files))}")
        if edited_files:
            ledger_lines.append(f"• Modified: {', '.join(sorted(edited_files))}")
        if executed_commands:
            ledger_lines.append(f"• Executed: {', '.join(executed_commands[:5])}")
        if not (read_files or edited_files or executed_commands):
            if not key_turns:
                return None, 0, 0, {}
            for snippet in key_turns[:3]:
                ledger_lines.append(f"• Context: {snippet}")

        if digest_text:
            ledger_lines.append("")
            ledger_lines.append(digest_text)

        consolidated_text = "\n".join(ledger_lines)
        folded_tokens = count_tokens(consolidated_text)

        provenance_warnings: List[str] = []
        if digest_text:
            try:
                from tokensafe.memory_guard import verify_literal_provenance

                src_texts = (
                    list(key_turns)
                    + list(executed_commands)
                    + sorted(read_files)
                    + sorted(edited_files)
                    + [str(state.get("goal_full") or ""), str(state.get("goal") or "")]
                )
                prov = verify_literal_provenance(digest_text, src_texts)
                provenance_warnings = list(prov.get("ungrounded") or [])
            except Exception:
                provenance_warnings = []

        saved_tokens = max(0, orig_tokens - folded_tokens)
        stats = {
            "read_files_count": len(read_files),
            "edited_files_count": len(edited_files),
            "executed_commands_count": len(executed_commands),
            "saved_tokens": saved_tokens,
            "orig_tokens": orig_tokens,
            "folded_tokens": folded_tokens,
            "orientation_digest": digest_dict,
            "provenance_warnings": provenance_warnings,
        }
        return consolidated_text, orig_tokens, folded_tokens, stats
    @staticmethod
    def fold_failed_tool_chains(
        messages: List[Dict[str, Any]],
        *,
        keep_tail: int = 4,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Collapse runs of consecutive failed tool-result messages before Epoch Rollover.

        Preserves the most recent ``keep_tail`` messages verbatim so active
        debugging stays intact; replaces older back-to-back failure outputs
        (>=2 consecutive error results) with one compact dead-end digest.
        Returns ``(new_messages, collapsed_count)``.
        """
        if not messages or len(messages) <= keep_tail + 2:
            return messages, 0

        _ERR_HINTS = (
            "traceback (most recent call last)",
            "command exited with code 1",
            "command exited with code 2",
            "syntaxerror:",
            "importerror:",
            "modulenotfounderror:",
            "typeerror:",
            "assertionerror:",
            "encountered error in tool execution",
            '"iserror": true',
        )

        def _is_failed_tool_msg(msg: Dict[str, Any]) -> bool:
            role = str(msg.get("role") or "").lower()
            if role not in ("tool", "function"):
                return False
            raw = msg.get("content")
            if isinstance(raw, list):
                text = " ".join(str(b.get("text") or "") for b in raw if isinstance(b, dict))
            else:
                text = str(raw or "")
            low = text.lower()
            return bool(msg.get("is_error")) or any(h in low for h in _ERR_HINTS)

        cutoff = len(messages) - max(0, keep_tail)
        out: List[Dict[str, Any]] = []
        collapsed = 0
        i = 0
        while i < cutoff:
            if not _is_failed_tool_msg(messages[i]):
                out.append(messages[i])
                i += 1
                continue
            j = i
            while j < cutoff and _is_failed_tool_msg(messages[j]):
                j += 1
            run_len = j - i
            if run_len >= 2:
                out.append({
                    "role": messages[i].get("role") or "tool",
                    "content": f"[TokenSafe: collapsed {run_len} consecutive failed tool results prior to active tail]",
                })
                collapsed += run_len
            else:
                out.append(messages[i])
            i = j
        out.extend(messages[cutoff:])
        return out, collapsed
