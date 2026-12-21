"""Child-session sources for subagent delegation digests.

A parent host hook (PostToolUse of an Agent/Task call) asks this module where the
child's rollout lives and returns normalized transcript entries:

- Claude Code / Antigravity JSONL: ``<transcript-base>/subagents/*.jsonl`` next to
  the parent transcript (the original source).
- ZCode: subagent sessions live in ``~/.zcode/cli/db/db.sqlite`` (``session``
  rows with ``parent_id`` / ``session_task_link``, message+part rows). ZCode does
  not run hooks in subagent sessions and writes no rollout JSONL for them, so the
  DB is the only place the child's work is visible.

All shapes are normalized to Claude-compatible entries
``{"message": {"role": ..., "content": [...]}}`` so the existing
``extract_read_files`` and digest code can consume them unchanged.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import sqlite3
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional

_MAX_CHILD_SESSIONS = 8
_CHILD_TTL_SECONDS = 15 * 60


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _parse_json(value: Any) -> Any:
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except Exception:
            return None
    return value


# ---------------------------------------------------------------------------
# Transcript files (Claude Code, Antigravity)
# ---------------------------------------------------------------------------

def find_child_transcript(parent_transcript: str) -> Optional[str]:
    """Newest subagent rollout owned by the parent's session, if any."""
    parent = str(parent_transcript or "").strip()
    if not parent or not os.path.isfile(parent):
        return None
    base = os.path.splitext(os.path.abspath(parent))[0]
    candidates: List[str] = []
    for root in (os.path.join(base, "subagents"), os.path.join(os.path.dirname(os.path.abspath(parent)), "subagents")):
        if not os.path.isdir(root):
            continue
        try:
            for name in os.listdir(root):
                if name.endswith(".jsonl"):
                    candidates.append(os.path.join(root, name))
        except OSError:
            continue
    if not candidates:
        return None
    newest = max(candidates, key=lambda p: os.path.getmtime(p))
    try:
        if time.time() - os.path.getmtime(newest) > _CHILD_TTL_SECONDS:
            return None
    except OSError:
        return None
    return newest


def read_jsonl_records(path: str) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except Exception as _ts_exc:
                    _ts_record_swallowed('subagent_sources', _ts_exc)
                    continue
                if isinstance(entry, dict):
                    records.append(entry)
    except OSError:
        return []
    return records


# ---------------------------------------------------------------------------
# ZCode SQLite source
# ---------------------------------------------------------------------------

def zcode_db_path() -> str:
    override = os.environ.get("TOKENSAFE_ZCODE_DB", "").strip()
    if override:
        return os.path.expanduser(override)
    return os.path.join(os.path.expanduser("~"), ".zcode", "cli", "db", "db.sqlite")


def _session_id_variants(value: str) -> List[str]:
    raw = str(value or "").strip()
    if not raw:
        return []
    out = [raw]
    if raw.startswith("sess_"):
        out.append(raw[len("sess_"):])
    else:
        out.append("sess_" + raw)
    return list(dict.fromkeys(out))


def _connect_readonly(path: str) -> sqlite3.Connection:
    uri = "file:" + path.replace("?", "%3f").replace("#", "%23") + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=0.25)
    con.execute("PRAGMA query_only = ON")
    return con


def find_zcode_child_session_ids(con: sqlite3.Connection, parent_session_id: str, now: Optional[float] = None) -> List[str]:
    """Child session ids owned by the parent, newest first, within the freshness window."""
    ids = _session_id_variants(parent_session_id)
    if not ids:
        return []
    first_id = ids[0]
    second_id = ids[1] if len(ids) > 1 else first_id
    rows: List[tuple] = []
    try:
        rows = con.execute(
            "SELECT id, time_updated FROM session "
            "WHERE parent_id IN (?, ?) "
            "   OR id IN (SELECT child_session_id FROM session_task_link WHERE parent_session_id IN (?, ?)) "
            "ORDER BY time_updated DESC LIMIT ?",
            (first_id, second_id, first_id, second_id, _MAX_CHILD_SESSIONS),
        ).fetchall()
    except sqlite3.Error:
        try:
            rows = con.execute(
                "SELECT id, time_updated FROM session WHERE parent_id IN (?, ?) "
                "ORDER BY time_updated DESC LIMIT ?",
                (first_id, second_id, _MAX_CHILD_SESSIONS),
            ).fetchall()
        except sqlite3.Error:
            return []
    cutoff = (now if now is not None else time.time()) - _CHILD_TTL_SECONDS
    out: List[str] = []
    for row in rows:
        sid = str(row[0] or "")
        if not sid:
            continue
        ts = row[1] if len(row) > 1 else None
        try:
            ts_sec = float(ts) / 1000.0 if float(ts) > 10**11 else float(ts)
        except (TypeError, ValueError):
            ts_sec = None
        if ts_sec is not None and ts_sec < cutoff:
            continue
        out.append(sid)
    return out


def _message_blocks(entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Claude content blocks from one ZCode message data object."""
    blocks: List[Dict[str, Any]] = []
    content = entry.get("content")
    if isinstance(content, str) and content.strip():
        blocks.append({"type": "text", "text": content})
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and isinstance(block.get("text"), str):
                blocks.append({"type": "text", "text": block["text"]})
            elif btype == "tool_use" and block.get("name"):
                blocks.append({"type": "tool_use", "name": str(block["name"]),
                               "input": block.get("input") if isinstance(block.get("input"), dict) else {}})
    tool_calls = entry.get("toolCalls") if isinstance(entry.get("toolCalls"), list) else []
    if not tool_calls and isinstance(entry.get("tool_calls"), list):
        tool_calls = entry["tool_calls"]
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        name = tc.get("name") or tc.get("tool_name")
        args = tc.get("input") if isinstance(tc.get("input"), dict) else (
            tc.get("args") if isinstance(tc.get("args"), dict) else {})
        if name:
            blocks.append({"type": "tool_use", "name": str(name), "input": args})
    return blocks


def _part_block(part: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ptype = part.get("type")
    if ptype == "tool":
        state = _as_dict(part.get("state"))
        args = state.get("input") if isinstance(state.get("input"), dict) else None
        if args is None:
            args = part.get("input") if isinstance(part.get("input"), dict) else part.get("args")
        name = part.get("tool") or part.get("name") or ""
        if not name:
            return None
        return {"type": "tool_use", "name": str(name), "input": args if isinstance(args, dict) else {}}
    if ptype == "text":
        if part.get("synthetic"):
            return None
        text = part.get("text")
        if isinstance(text, str) and text.strip():
            return {"type": "text", "text": text}
    return None


def load_zcode_child_records(con: sqlite3.Connection, child_session_id: str) -> List[Dict[str, Any]]:
    try:
        messages = con.execute(
            "SELECT id, data FROM message WHERE session_id = ? ORDER BY sequence, time_created, id",
            (child_session_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    if not messages:
        return []
    parts_by_message: Dict[str, List[Dict[str, Any]]] = {}
    try:
        part_rows = con.execute(
            "SELECT message_id, data FROM part WHERE session_id = ? ORDER BY message_id, sequence, time_created, id",
            (child_session_id,),
        ).fetchall()
        for message_id, data in part_rows:
            part = _parse_json(data)
            if isinstance(part, dict):
                parts_by_message.setdefault(str(message_id), []).append(part)
    except sqlite3.Error:
        parts_by_message = {}

    records: List[Dict[str, Any]] = []
    for message_id, data in messages:
        entry = _as_dict(_parse_json(data))
        role = str(entry.get("role") or "assistant")
        blocks: List[Dict[str, Any]] = []
        for part in parts_by_message.get(str(message_id), []):
            block = _part_block(part)
            if block is not None:
                blocks.append(block)
        if not blocks:
            blocks = _message_blocks(entry)
        if blocks:
            records.append({"message": {"role": role, "content": blocks}})
    return records


def zcode_child_records(parent_session_id: str, db_path: Optional[str] = None, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Newest child session's records from the ZCode DB, or None."""
    path = db_path or zcode_db_path()
    if not path or not os.path.isfile(path):
        return None
    try:
        con = _connect_readonly(path)
    except sqlite3.Error:
        return None
    try:
        child_ids = find_zcode_child_session_ids(con, parent_session_id, now=now)
        if not child_ids:
            return None
        for child_id in child_ids:
            records = load_zcode_child_records(con, child_id)
            if records:
                return {"records": records, "label": child_id}
        return None
    except sqlite3.Error:
        return None
    finally:
        try:
            con.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Normalizer + source dispatcher
# ---------------------------------------------------------------------------

def normalize_records(records: Iterable[Any]) -> Iterator[Dict[str, Any]]:
    """Yield Claude-compatible ``{"message": {...}}`` entries for any host shape."""
    for raw in records:
        entry = _parse_json(raw)
        if not isinstance(entry, dict):
            continue
        yield from _normalize_one(entry)


def _normalize_one(entry: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    # Claude Code transcript row already carries its message object.
    message = entry.get("message")
    if isinstance(message, dict):
        role = str(message.get("role") or "assistant")
        content = message.get("content")
        blocks: List[Dict[str, Any]] = []
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_use":
                    name = block.get("name") or block.get("tool_name")
                    args = block.get("input") if isinstance(block.get("input"), dict) else (
                        block.get("args") if isinstance(block.get("args"), dict) else {})
                    if name:
                        blocks.append({"type": "tool_use", "name": str(name), "input": args})
                elif btype == "text" and isinstance(block.get("text"), str):
                    blocks.append({"type": "text", "text": block["text"]})
                elif btype == "tool_result":
                    tc = block.get("content")
                    if isinstance(tc, str) and tc:
                        blocks.append({"type": "text", "text": tc})
                    elif isinstance(tc, list):
                        for sub in tc:
                            if isinstance(sub, dict) and isinstance(sub.get("text"), str):
                                blocks.append({"type": "text", "text": sub["text"]})
            # keep tool_calls / toolCall entries the original reader also accepted
            tool_calls = message.get("tool_calls") if isinstance(message.get("tool_calls"), list) else []
            single_call = message.get("toolCall") if isinstance(message.get("toolCall"), dict) else None
            if single_call is not None and not tool_calls:
                tool_calls = [single_call]
            if not blocks and not tool_calls:
                return
            msg_out = {"role": role, "content": blocks}
            if tool_calls:
                msg_out["tool_calls"] = tool_calls
            yield {"message": msg_out}
            return
        if isinstance(content, str) and content.strip():
            yield {"message": {"role": role, "content": [{"type": "text", "text": content}]}}
            return
        if content is None:
            tool_calls = message.get("tool_calls") if isinstance(message.get("tool_calls"), list) else []
            if tool_calls:
                yield {"message": {"role": role, "content": [], "tool_calls": tool_calls}}
                return
        yield {"message": message}
        return

    # A bare ZCode part row (or any tool/text event without a message wrapper).
    if "type" in entry and entry.get("type") in ("tool", "text"):
        block = _part_block(entry)
        if block is not None:
            yield {"message": {"role": "assistant", "content": [block]}}
        return

    # ZCode message row: {"role": ..., "content"/"toolCalls": ...}
    if "role" in entry:
        blocks = _message_blocks(entry)
        if blocks:
            yield {"message": {"role": str(entry.get("role") or "assistant"), "content": blocks}}
        return

    # Generic tool event: {"tool_name"/"toolCall"/"name", "input"/"args": ...}
    tool_call = entry.get("toolCall") if isinstance(entry.get("toolCall"), dict) else {}
    name = tool_call.get("name") or entry.get("tool_name") or entry.get("toolName")
    if name:
        raw_args = tool_call.get("args") if tool_call.get("args") is not None else tool_call.get("input")
        if raw_args is None:
            raw_args = entry.get("tool_input") if entry.get("tool_input") is not None else (
                entry.get("input") if entry.get("input") is not None else entry.get("args"))
        raw_args = _parse_json(raw_args)
        yield {"message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": str(name), "input": raw_args if isinstance(raw_args, dict) else {}}
        ]}}


def find_child_records(parent_session_id: str, parent_transcript: str = "", agent: str = "",
                       now: Optional[float] = None, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Resolve the child transcript: file rollout first, then the ZCode session DB."""
    path = find_child_transcript(parent_transcript) if parent_transcript else None
    if path:
        return {
            "path": os.path.abspath(path),
            "records": read_jsonl_records(path),
            "label": os.path.basename(path),
        }
    zcode = zcode_child_records(parent_session_id, db_path=db_path, now=now)
    if zcode:
        return {
            "path": "",
            "records": zcode.get("records") or [],
            "label": zcode.get("label") or "",
        }
    return None
